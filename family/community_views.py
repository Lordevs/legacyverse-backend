"""Tree visibility, profile tree cards and join requests (see ``community``)."""
from django.db import IntegrityError
from drf_spectacular.utils import extend_schema
from rest_framework import permissions, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from . import community
from .serializers import JoinRequestSerializer, VisibilitySerializer
from .services import FamilyError
from .views import _error, serialize_join_request, tree_payload


@extend_schema(tags=["Family Tree"], request=VisibilitySerializer, summary="Make the tree public or private (owner)")
@api_view(["PATCH"])
@permission_classes([permissions.IsAuthenticated])
def tree_visibility(request):
    ser = VisibilitySerializer(data=request.data)
    if not ser.is_valid():
        return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
    try:
        community.set_visibility(request.user, ser.validated_data["is_public"], ser.validated_data["accept_terms"])
    except FamilyError as exc:
        return _error(exc)
    return Response({"tree": tree_payload(request)})


@extend_schema(tags=["Family Tree"], summary="Does this member have a family tree, and are you in it?")
@api_view(["GET"])
@permission_classes([permissions.AllowAny])
def profile_tree(request, username):
    try:
        return Response(community.profile_tree_info(request.user, username))
    except FamilyError as exc:
        return _error(exc)


@extend_schema(tags=["Family Tree"], request=JoinRequestSerializer, summary="Ask to join someone's family tree")
@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
def create_join_request(request):
    ser = JoinRequestSerializer(data=request.data)
    if not ser.is_valid():
        return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
    d = ser.validated_data
    try:
        req = community.create_join_request(request.user, d["username"], d["relation"], d.get("message", ""))
    except FamilyError as exc:
        return _error(exc)
    return Response(serialize_join_request(request, req), status=status.HTTP_201_CREATED)


@extend_schema(tags=["Family Tree"], summary="Let a requester into the tree (owner)")
@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
def approve_join_request(request, request_id):
    try:
        community.decide_join_request(request.user, request_id, approve=True)
    except FamilyError as exc:
        return _error(exc)
    except IntegrityError:
        return Response({"error": "That relationship conflicts with the tree.", "code": "conflict"}, status=400)
    return Response({"tree": tree_payload(request)})


@extend_schema(tags=["Family Tree"], summary="Decline a join request (owner) or withdraw your own")
@api_view(["POST", "DELETE"])
@permission_classes([permissions.IsAuthenticated])
def decline_join_request(request, request_id):
    try:
        community.decide_join_request(request.user, request_id, approve=False)
    except FamilyError as exc:
        return _error(exc)
    return Response({"tree": tree_payload(request)})


@extend_schema(tags=["Family Tree"], summary="Read-only preview of a public family tree")
@api_view(["GET"])
@permission_classes([permissions.AllowAny])
def profile_tree_preview(request, username):
    try:
        return Response(community.preview_tree(username))
    except FamilyError as exc:
        return _error(exc)
