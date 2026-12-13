"""Connect the Terraform layers of one stage: pass values forward, guard destroys backward.

A layered stage has one Terraform root and one state per layer, applied in the order that
deploy/terraform/layers.toml gives. The Makefile runs this script when LAYER is set:

  tf_layers.py handoff WS LAYER        write the upstream outputs LAYER declares as variables
                                       to its upstream.auto.tfvars.json
  tf_layers.py check-destroy WS LAYER  fail while a later layer still has resources

Terraform's JSON can hold secrets. Only names and counts from it are ever printed.
"""

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TF_ROOTS = Path("deploy/terraform")
LAYERS_FILE = TF_ROOTS / "layers.toml"
HANDOFF_FILE = "upstream.auto.tfvars.json"
USAGE = "usage: tf_layers.py {handoff|check-destroy} WS LAYER"

# Only a comment that starts its line is removed: "/*" also occurs inside strings (IAM ARNs).
BLOCK_COMMENT = re.compile(r"^[ \t]*/\*.*?\*/", re.MULTILINE | re.DOTALL)
VARIABLE = re.compile(r'^[ \t]*variable[ \t]+"?([\w-]+)"?[ \t]*\{', re.MULTILINE)


class LayerError(Exception):
    """A failure to report to the user. The message never contains a Terraform value."""


def _layer_root(ws: str, layer: str) -> Path:
    """The layer's Terraform root, relative to the repo root."""
    return TF_ROOTS / f"{ws}-{layer}"


def _stage_layers(root: Path, ws: str) -> list[str]:
    """The layers of stage ws, in apply order."""
    path = root / LAYERS_FILE
    if not path.is_file():
        raise LayerError(f"missing {LAYERS_FILE}")
    try:
        config = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise LayerError(f"{LAYERS_FILE} is not valid TOML: {exc}") from exc
    workstreams = config.get("workstreams")
    if not isinstance(workstreams, dict) or ws not in workstreams:
        raise LayerError(f"workstream {ws} is not in [workstreams] of {LAYERS_FILE}")
    layers = workstreams[ws]
    if not isinstance(layers, list) or not all(isinstance(layer, str) for layer in layers):
        raise LayerError(f"workstream {ws} in {LAYERS_FILE} must be a list of layer names")
    return layers


def _terraform(root: Path, layer_root: Path, *args: str) -> str:
    """Run terraform in layer_root and return its stdout. Its stderr is shown only on failure."""
    try:
        result = subprocess.run(
            ["terraform", f"-chdir={layer_root}", *args],
            cwd=root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            check=False,
        )
    except OSError as exc:
        raise LayerError(f"can't run terraform for {layer_root}: {exc.strerror}") from exc
    if result.returncode != 0:
        sys.stderr.write(result.stderr)
        raise LayerError(f"terraform {args[0]} failed for {layer_root}")
    return result.stdout


def _read_json(root: Path, layer_root: Path, command: str) -> dict:
    """Init layer_root against its own backend, then return `terraform <command> -json`."""
    if not (root / layer_root / "backend.hcl").is_file():
        raise LayerError(
            f"missing {layer_root}/backend.hcl: copy {layer_root}/backend.hcl.example "
            f"to {layer_root}/backend.hcl and fill it in"
        )
    _terraform(root, layer_root, "init", "-backend-config=backend.hcl", "-input=false")
    stdout = _terraform(root, layer_root, command, "-json")
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict):
        raise LayerError(f"terraform {command} -json for {layer_root} did not print a JSON object")
    return data


def _declared_variables(layer_dir: Path) -> set[str]:
    names: set[str] = set()
    for path in layer_dir.glob("*.tf"):
        names.update(VARIABLE.findall(BLOCK_COMMENT.sub("", path.read_text(encoding="utf-8"))))
    return names


def _handoff(root: Path, ws: str, layers: list[str], layer: str) -> None:
    upstream = layers[: layers.index(layer)]
    if not upstream:
        return
    target = _layer_root(ws, layer)
    if not (root / target).is_dir():
        raise LayerError(f"no Terraform root {target}")
    declared = _declared_variables(root / target)

    values: dict[str, object] = {}
    source: dict[str, Path] = {}
    for name in upstream:
        layer_root = _layer_root(ws, name)
        outputs = _read_json(root, layer_root, "output")
        if not outputs:
            make_args = f"WS={ws} LAYER={name}"
            raise LayerError(
                f"{layer_root} has no outputs, so it isn't applied: "
                f"run make tf-plan {make_args}, then make tf-apply {make_args}"
            )
        for key in sorted(declared & outputs.keys()):
            if outputs[key].get("sensitive"):
                raise LayerError(
                    f"output {key} of {layer_root} is sensitive: it can't be handed to {target}"
                )
            if key in source:
                raise LayerError(f"output {key} is in both {source[key]} and {layer_root}")
            values[key] = outputs[key]["value"]
            source[key] = layer_root

    path = root / target / HANDOFF_FILE
    partial = path.with_name(f"{HANDOFF_FILE}.tmp")
    partial.write_text(json.dumps(values, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(partial, path)
    print(f"handed over to {target}: {', '.join(sorted(values)) or 'nothing'}")


def _count_managed(module: dict) -> int:
    """Managed resources in a state module and everything nested in it. Data sources don't count."""
    own = sum(resource.get("mode") == "managed" for resource in module.get("resources", []))
    return own + sum(_count_managed(child) for child in module.get("child_modules", []))


def _check_destroy(root: Path, ws: str, layers: list[str], layer: str) -> None:
    later = layers[layers.index(layer) + 1 :]
    for name in reversed(later):
        layer_root = _layer_root(ws, name)
        state = _read_json(root, layer_root, "show")
        # An empty state is {"format_version": ...} with no "values". Anything else is unknown.
        values = state.get("values", {"root_module": {}})
        module = values.get("root_module") if isinstance(values, dict) else None
        if "format_version" not in state or not isinstance(module, dict):
            raise LayerError(f"can't tell whether {layer_root} is empty from terraform show -json")
        count = _count_managed(module)
        if count:
            raise LayerError(
                f"{layer_root} still has {count} resource(s) and is applied after "
                f"{_layer_root(ws, layer)}: run make tf-destroy WS={ws} LAYER={name} first"
            )


COMMANDS = {"handoff": _handoff, "check-destroy": _check_destroy}


def main(argv: list[str], root: Path = REPO_ROOT) -> int:
    try:
        if len(argv) != 3 or argv[0] not in COMMANDS:
            raise LayerError(USAGE)
        command, ws, layer = argv
        layers = _stage_layers(root, ws)
        if layer not in layers:
            raise LayerError(f"layer {layer} of workstream {ws} is not in {LAYERS_FILE}")
        COMMANDS[command](root, ws, layers, layer)
    except (LayerError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
