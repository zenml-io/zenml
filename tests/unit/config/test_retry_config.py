from zenml.config.retry_config import StepRetryConfig


def test_step_retry_config_default_backoff() -> None:
    """Verify StepRetryConfig.backoff defaults to 1 so retries keep delay."""
    config = StepRetryConfig(max_retries=3, delay=10)
    assert config.backoff == 1
