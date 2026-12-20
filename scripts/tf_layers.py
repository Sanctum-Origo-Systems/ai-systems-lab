"""Connect the Terraform layers of one stage: pass values forward, guard destroys backward.

A layered stage has one Terraform root and one state per layer, applied in the order that
deploy/terraform/layers.toml gives. The Makefile runs this script when LAYER is set:

  tf_layers.py handoff WS LAYER        write the upstream outputs LAYER declares as variables
                                       to its upstream.auto.tfvars.json
  tf_layers.py check-destroy WS LAYER  fail while a later layer still has resources
  tf_layers.py destroy-all WS [--include-base]
                                       destroy every layer of WS, last first, after one yes

destroy-all never skips the question. It plans the destroy of every layer that still holds
resources and saves each plan, shows them all, and asks for `yes` once. Only then does it apply
the saved plans in reverse order, each after the same guard as check-destroy, and it stops at
the first failure. A saved plan is applied as it was shown, so nothing is destroyed that wasn't
in the plans. base, which every stage shares, is included only with --include-base, last.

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
USAGE = (
    "usage: tf_layers.py {handoff|check-destroy} WS LAYER, "
    "or tf_layers.py destroy-all WS [--include-base]"
)
BASE_ROOT = TF_ROOTS / "base"
TF_INPUTS = ("backend.hcl", "terraform.tfvars")
# The saved destroy plans. Not tfplan, so make tf-apply can never apply one.
DESTROY_PLAN = "tfdestroy"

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
        count = _managed_count(root, layer_root)
        if count:
            raise LayerError(
                f"{layer_root} still has {count} resource(s) and is applied after "
                f"{_layer_root(ws, layer)}: run make tf-destroy WS={ws} LAYER={name} first"
            )


def _managed_count(root: Path, layer_root: Path) -> int:
    """Managed resources in layer_root's state, read as check-destroy reads it."""
    state = _read_json(root, layer_root, "show")
    # An empty state is {"format_version": ...} with no "values". Anything else is unknown.
    values = state.get("values", {"root_module": {}})
    module = values.get("root_module") if isinstance(values, dict) else None
    if "format_version" not in state or not isinstance(module, dict):
        raise LayerError(f"can't tell whether {layer_root} is empty from terraform show -json")
    return _count_managed(module)


def _stream(root: Path, layer_root: Path, *args: str) -> bool:
    """Run terraform in layer_root with its output shown as it comes. True if it succeeded."""
    sys.stdout.flush()
    try:
        result = subprocess.run(
            ["terraform", f"-chdir={layer_root}", *args],
            cwd=root,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except OSError as exc:
        raise LayerError(f"can't run terraform for {layer_root}: {exc.strerror}") from exc
    return result.returncode == 0


def _ask(prompt: str) -> str:
    """The person's answer. No terminal, end of input or Ctrl-C all count as no."""
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return ""


def _rerun_hint(ws: str, layer: str | None) -> str:
    alone = f"make tf-destroy WS={ws} LAYER={layer}" if layer else "make tf-destroy WS=base"
    return (
        f"fix the cause, then run make tf-destroy-all WS={ws} again, which skips the layers "
        f"that are already empty, or destroy this one alone with {alone}"
    )


def _destroy_all(root: Path, ws: str, layers: list[str], include_base: bool) -> None:
    # (layer name or None for base, its root), in the order they are destroyed.
    roots: list[tuple[str | None, Path]] = [
        (name, _layer_root(ws, name)) for name in reversed(layers)
    ]
    if include_base:
        roots.append((None, BASE_ROOT))
    for _, layer_root in roots:
        for name in TF_INPUTS:
            if not (root / layer_root / name).is_file():
                raise LayerError(
                    f"missing {layer_root}/{name}: copy {layer_root}/{name}.example "
                    f"to {layer_root}/{name} and fill it in"
                )

    planned: list[tuple[str | None, Path]] = []
    try:
        for layer, layer_root in roots:
            count = _managed_count(root, layer_root)
            if not count:
                print(f"{layer_root} holds nothing: skipped")
                continue
            print(f"\n=== {layer_root}: the plan to destroy its {count} resource(s)")
            if layer is not None:
                _handoff(root, ws, layers, layer)
            planned.append((layer, layer_root))
            if not _stream(
                root, layer_root, "plan", "-destroy", "-input=false", f"-out={DESTROY_PLAN}"
            ):
                raise LayerError(f"the destroy plan of {layer_root} failed: nothing was destroyed")
        if not planned:
            print(f"nothing to destroy in workstream {ws}")
            return

        print(f"\nmake tf-destroy-all WS={ws} destroys, in this order, what the plans above show:")
        for number, (layer, layer_root) in enumerate(planned, 1):
            shared = (
                "  <- base: SHARED by every stage, not only by this one" if layer is None else ""
            )
            print(f"  {number}. {layer_root}{shared}")
        if not include_base:
            print("base is kept: every stage shares it. Add INCLUDE_BASE=1 to destroy it as well.")
        what = "these layers and base, which every stage shares" if include_base else "these layers"
        if _ask(f"Type yes to destroy {what}: ") != "yes":
            raise LayerError("not confirmed: nothing was destroyed")

        for layer, layer_root in planned:
            print(f"\n=== destroying {layer_root}")
            try:
                if layer is not None:
                    _check_destroy(root, ws, layers, layer)
                if not _stream(root, layer_root, "apply", "-input=false", DESTROY_PLAN):
                    raise LayerError(f"terraform apply of the destroy plan failed for {layer_root}")
            except LayerError as exc:
                raise LayerError(
                    f"{exc}. Stopped at {layer_root}; the layers after it in the list were not "
                    f"touched. To go on, {_rerun_hint(ws, layer)}"
                ) from exc
        print(f"\ndestroyed: {', '.join(str(layer_root) for _, layer_root in planned)}")
    finally:
        for _, layer_root in roots:
            (root / layer_root / DESTROY_PLAN).unlink(missing_ok=True)


LAYER_COMMANDS = {"handoff": _handoff, "check-destroy": _check_destroy}


def main(argv: list[str], root: Path = REPO_ROOT) -> int:
    try:
        if argv[:1] == ["destroy-all"] and argv[2:] in ([], ["--include-base"]) and len(argv) > 1:
            ws = argv[1]
            _destroy_all(root, ws, _stage_layers(root, ws), argv[2:] == ["--include-base"])
            return 0
        if len(argv) != 3 or argv[0] not in LAYER_COMMANDS:
            raise LayerError(USAGE)
        command, ws, layer = argv
        layers = _stage_layers(root, ws)
        if layer not in layers:
            raise LayerError(f"layer {layer} of workstream {ws} is not in {LAYERS_FILE}")
        LAYER_COMMANDS[command](root, ws, layers, layer)
    except (LayerError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
