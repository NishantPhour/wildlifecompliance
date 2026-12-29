from rest_framework.permissions import IsAuthenticated


class AuthenticateAPIRequests(IsAuthenticated):
    """Require authentication for application API routes, not payment callbacks."""

    def has_permission(self, request, view):
        if request.path_info == '/api' or request.path_info.startswith('/api/'):
            return super().has_permission(request, view)
        return True
