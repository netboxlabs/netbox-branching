from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ObjectDoesNotExist
from django.http import HttpResponseBadRequest, HttpResponseRedirect
from django.utils.translation import gettext as _

from .choices import BranchStatusChoices
from .constants import COOKIE_NAME, EXEMPT_PATHS, QUERY_PARAM
from .utilities import BranchNotReady, get_active_branch, is_api_request

__all__ = ('BranchMiddleware',)


class BranchMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def _apply_branch_cookie(self, response, branch, branch_change):
        """
        Apply or remove the branch cookie on the given response.

        Cookie attributes mirror Django's SESSION_COOKIE_* settings so the
        branch cookie is treated consistently with the session cookie by the
        browser (in particular, SameSite must be set explicitly — browsers
        that don't default to Lax will otherwise drop the cookie on
        cross-site navigation, causing branch writes to leak to main).
        """
        if branch:
            response.set_cookie(
                COOKIE_NAME,
                branch.schema_id,
                domain=settings.SESSION_COOKIE_DOMAIN,
                path=settings.SESSION_COOKIE_PATH,
                secure=settings.SESSION_COOKIE_SECURE,
                samesite=settings.SESSION_COOKIE_SAMESITE,
            )
        elif branch_change:
            response.delete_cookie(
                COOKIE_NAME,
                domain=settings.SESSION_COOKIE_DOMAIN,
                path=settings.SESSION_COOKIE_PATH,
                samesite=settings.SESSION_COOKIE_SAMESITE,
            )

    @staticmethod
    def _branch_still_working(schema_id):
        """
        Return True if the branch with the given schema ID exists and may yet become ready.
        """
        from .models import Branch

        return Branch.objects.filter(schema_id=schema_id, status__in=BranchStatusChoices.WORKING).exists()

    def __call__(self, request):

        # Skip branch activation for exempt paths
        if request.path in EXEMPT_PATHS:
            return self.get_response(request)

        # Set/clear the active Branch on the request
        try:
            branch = get_active_branch(request)
        except ObjectDoesNotExist:
            return HttpResponseBadRequest('Invalid branch identifier')
        except BranchNotReady:
            return HttpResponseBadRequest(_('Selected branch is not ready.'))
        request.active_branch = branch

        # A cookie present with no branch active is stale (e.g. the branch was archived, merged or is syncing)
        stale_cookie = not branch and COOKIE_NAME in request.COOKIES

        # A job queued from this request copies its cookies: drop a branch that is gone for good so the job
        # runs in main, but keep one that is only unready (e.g. syncing) so the job fails instead.
        if stale_cookie and not self._branch_still_working(request.COOKIES[COOKIE_NAME]):
            del request.COOKIES[COOKIE_NAME]

        response = self.get_response(request)

        # Set/clear the branch cookie (for non-API requests)
        if not is_api_request(request):
            # Check if a branch is being activated/deactivated, or if a stale cookie existed
            branch_change = QUERY_PARAM in request.GET or stale_cookie

            # Redirect to dashboard if branch activation/deactivation results in 404
            if branch_change and response.status_code == 404:
                # Construct a more informative error message
                branch_name = f"branch '{branch.name}'" if branch else 'main'
                requested_url = request.path
                messages.warning(
                    request,
                    _('The requested object at {url} does not exist in {branch_name}.').format(
                        url=requested_url, branch_name=branch_name
                    ),
                )

                # Create redirect response and apply cookie operations to it
                redirect_response = HttpResponseRedirect('/')
                self._apply_branch_cookie(redirect_response, branch, branch_change)
                return redirect_response

            # Set/clear cookie on the normal response
            self._apply_branch_cookie(response, branch, branch_change)

        return response
