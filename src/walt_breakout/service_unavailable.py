"""Keep the account controls available when optional research cannot initialize."""


class ServiceUnavailable:
    def __init__(self, message):
        self.message = message

    def snapshot(self):
        return {"errors": {"policy": self.message}, "alerts_enabled": 0}

    def start(self):
        return False

    def shutdown(self):
        return None

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def unavailable(*args, **kwargs):
            raise ValueError(self.message)

        return unavailable
