from rest_framework.permissions import BasePermission


class IsOwner(BasePermission):
    """Access to an object — its owner only. ДЗ47's rubric explicitly
    asks for "кастомні дозволи для власника" (custom owner permissions)
    as a second, explicit DRF-level check — on top of (not instead of)
    the get_queryset() scoping each ViewSet already does.

    Deliberately NOT IsOwnerOrReadOnly (the lecture's own example):
    that would let any authenticated user read someone else's
    financial data via GET/HEAD/OPTIONS, which get_queryset() already
    treats as forbidden (a non-owner's object isn't even in their
    queryset — see each ViewSet's get_queryset()). This permission
    mirrors that: owner can do everything, anyone else nothing, no
    read exception.

    get_queryset() still has to stay, even with this permission in
    place: DRF only calls has_object_permission() for detail actions
    (retrieve/update/destroy), never per-row while building a `list`
    queryset — without the filter in get_queryset(), `GET
    /api/v2/transactions/` would return every user's transactions.
    """

    def has_object_permission(self, request, view, obj):
        return obj.user == request.user
