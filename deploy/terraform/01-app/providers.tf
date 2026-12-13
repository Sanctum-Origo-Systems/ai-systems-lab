provider "aws" {
  region = var.aws_region

  # Every resource is tagged through default_tags, so resources only set Name.
  default_tags {
    tags = {
      project    = "ai-systems-lab"
      workstream = "01"
      ttl        = var.ttl
    }
  }
}
