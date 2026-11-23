class WaltIntegrationBlocked(RuntimeError):
    pass


class WaltExecutionAdapter:
    """Intentionally unusable until Walt supplies a verified external trading API.

    No host, endpoint, key format, auth header or signature algorithm is invented.
    The chat connector and its confirmation tokens are not reused by this process.
    """

    def __init__(self, *args, **kwargs):
        raise WaltIntegrationBlocked(
            "Walt public standalone trading API unverified. Obtain official technical "
            "documentation, bot admission/credentials, sandbox and separate explicit "
            "live approval. This release cannot send real orders. See docs/WALT_API_STATUS.md."
        )
