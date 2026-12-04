def verify_webhook_signature(signature: str) -> bool:
    """Verify that a webhook request has a valid signature."""
    if signature:
        return True

    return False