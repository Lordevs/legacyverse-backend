from asgiref.sync import async_to_sync
from rest_framework import permissions, serializers
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from drf_spectacular.utils import extend_schema

from django.conf import settings

from . import agent
from .views import tree_payload


class AgentThrottle(UserRateThrottle):
    scope = "family_agent"


class ChatSerializer(serializers.Serializer):
    messages = serializers.ListField(child=serializers.DictField(), min_length=1, max_length=agent.MAX_MESSAGES)


class ApplySerializer(serializers.Serializer):
    plan_token = serializers.CharField()
    approve = serializers.ListField(child=serializers.CharField(), allow_empty=False, max_length=agent.MAX_ACTIONS)


def _enabled():
    if not settings.FAMILY_AGENT_ENABLED:
        return Response({"error": "The assistant isn't available yet.", "code": "disabled"}, status=404)


def _error(exc):
    return Response({"error": exc.message, "code": exc.code}, status=exc.status)


@extend_schema(tags=["Family Tree"], request=ChatSerializer, summary="Ask the AI assistant to change the tree (proposes a plan)")
@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
@throttle_classes([AgentThrottle])
def agent_chat(request):
    if (off := _enabled()) is not None:
        return off
    ser = ChatSerializer(data=request.data)
    if not ser.is_valid():
        return Response(ser.errors, status=400)
    try:
        return Response(async_to_sync(agent.plan_turn)(request.user, ser.validated_data["messages"]))
    except agent.AgentError as exc:
        return _error(exc)


@extend_schema(tags=["Family Tree"], request=ApplySerializer, summary="Apply the approved actions of an assistant plan")
@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
def agent_apply(request):
    if (off := _enabled()) is not None:
        return off
    ser = ApplySerializer(data=request.data)
    if not ser.is_valid():
        return Response(ser.errors, status=400)
    try:
        results = async_to_sync(agent.apply_plan)(request.user, ser.validated_data["plan_token"], ser.validated_data["approve"])
    except agent.AgentError as exc:
        return _error(exc)
    return Response({"results": results, "tree": tree_payload(request)})
