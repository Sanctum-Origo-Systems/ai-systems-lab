output "gpu_asg_name" {
  description = "Name of the GPU Auto Scaling group, for LAB_ASG_NAME."
  value       = aws_autoscaling_group.gpu.name
}

output "vllm_base_url" {
  description = "Base URL of vLLM behind the internal load balancer, for LAB_VLLM_BASE_URL. Only the ECS services can reach it."
  value       = "http://${aws_lb.admission.dns_name}:8000"
}
