class OrchestratorError(Exception):
    pass


class PermissionViolation(OrchestratorError):
    def __init__(self, department: str, paths: list[str]):
        self.department = department
        self.paths = paths
        super().__init__(f"{department} wrote outside its workspace: {', '.join(paths)}")


class GateBypassError(OrchestratorError):
    """Raised when something tries to integrate work that has not passed its gates."""


class SelfApprovalError(OrchestratorError):
    pass


class BudgetExceeded(OrchestratorError):
    pass


class ConfigError(OrchestratorError):
    pass
