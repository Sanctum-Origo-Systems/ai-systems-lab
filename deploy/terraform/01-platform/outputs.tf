# A later layer of this stage receives the outputs it declares as variables (see layers.toml).
# aws_region is not here: the later layers take it from 01-data, and one name may not come
# from two layers.

output "inference_backend" {
  description = "Which inference backend the workers call. The later layers must use the same one."
  value       = var.inference_backend
}

output "private_subnet_ids" {
  description = "Private subnets for the ECS services."
  value       = var.private_subnet_ids
}

output "ecs_cluster_arn" {
  description = "ARN of the ECS cluster the services run on."
  value       = aws_ecs_cluster.serving.arn
}

output "service_security_group_id" {
  description = "ID of the security group every ECS service uses."
  value       = aws_security_group.admission.id
}

output "admission_target_group_arn" {
  description = "ARN of the target group the admission service registers its tasks in."
  value       = aws_lb_target_group.admission.arn

  # ECS rejects a service whose target group is not yet attached to a load balancer, and the
  # listener attaches it. The service is in a later layer, so it can't wait for the listener itself.
  depends_on = [aws_lb_listener.http]
}

output "gpu_asg_arn" {
  description = "ARN of the GPU Auto Scaling group, for the autoscaler's permission to resize it."
  value       = aws_autoscaling_group.gpu.arn
}

output "gpu_asg_name" {
  description = "Name of the GPU Auto Scaling group, for LAB_ASG_NAME."
  value       = aws_autoscaling_group.gpu.name
}

output "vllm_base_url" {
  description = "Base URL of vLLM behind the internal load balancer, for LAB_VLLM_BASE_URL. Only the ECS services can reach it."
  value       = "http://${aws_lb.admission.dns_name}:8000"
}

output "served_model_name" {
  description = "Model name vLLM answers to, for LAB_VLLM_MODEL."
  value       = var.served_model_name
}

output "vllm_max_model_len" {
  description = "Longest sequence vLLM accepts, in tokens, for LAB_VLLM_MAX_MODEL_LEN."
  value       = var.vllm_max_model_len
}

output "gpu_max_size" {
  description = "The most GPU instances the vllm backend may run, for LAB_AUTOSCALER_MAX_REPLICAS."
  value       = var.gpu_max_size
}
