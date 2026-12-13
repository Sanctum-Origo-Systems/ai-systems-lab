# ---------------------------------------------------------------------------
# The Amazon Managed Service for Prometheus (AMP) workspace. The collector
# sidecars in 01-serving write to it. It is in this root because the
# measurements outlive the services that wrote them.
#
# Cost: the workspace has no charge of its own. AWS bills per sample ingested,
# stored and queried; 01-serving's observability.tf has the estimate. Destroying
# this stack deletes the workspace and its data.
# ---------------------------------------------------------------------------

resource "aws_prometheus_workspace" "serving" {
  alias = local.name

  tags = {
    Name = local.name
  }
}
