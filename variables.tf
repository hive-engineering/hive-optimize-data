variable "aws_region" {
  description = "AWS region"
  type        = string
  default     = "eu-central-1"
}

variable "environment" {
  description = "Environment name"
  type        = string
  default     = "production"
}

variable "schedule_enabled" {
  description = "Enable the EventBridge schedule"
  type        = bool
  default     = true
}

variable "tables_to_sync" {
  description = "List of tables to sync from Redshift events schema"
  type        = list(string)
  default = [
    "aggregated_performance_metrics_daily",
    "lever_traffic_daily"
  ]
}