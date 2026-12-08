from rest_framework.pagination import PageNumberPagination
from rest_framework.settings import api_settings

from accounts.permissions import IsManager


class ManagerPagination(PageNumberPagination):
    page_size = 100

    def paginate_queryset(self, queryset, request, view=None):
        self.page_size = type(self).page_size if IsManager().has_permission(request, view) else api_settings.PAGE_SIZE
        return super().paginate_queryset(queryset, request, view)
