from django.urls import path

from . import agent_views, community_views, views

urlpatterns = [
    path("tree/", views.get_tree, name="family_tree"),
    path("tree/visibility/", community_views.tree_visibility, name="family_tree_visibility"),
    path("profile/<str:username>/", community_views.profile_tree, name="family_profile_tree"),
    path("profile/<str:username>/preview/", community_views.profile_tree_preview, name="family_profile_preview"),
    path("join-requests/", community_views.create_join_request, name="family_join_request"),
    path("join-requests/<uuid:request_id>/approve/", community_views.approve_join_request, name="family_join_approve"),
    path("join-requests/<uuid:request_id>/decline/", community_views.decline_join_request, name="family_join_decline"),
    path("agent/", agent_views.agent_chat, name="family_agent"),
    path("agent/apply/", agent_views.agent_apply, name="family_agent_apply"),
    path("people/", views.add_person, name="family_add_person"),
    path("people/match/", views.match_people, name="family_match_people"),
    path("people/<uuid:person_id>/", views.person_detail, name="family_person"),
    path("invites/", views.invites, name="family_invites"),
    path("invites/<str:token>/", views.invite_detail, name="family_invite"),
    path("invites/<str:token>/accept/", views.accept_invite, name="family_invite_accept"),
    path("members/search/", views.search_members, name="family_member_search"),
    path("people/<uuid:person_id>/link-account/", views.link_account, name="family_link_account"),
    path("people/<uuid:person_id>/relation/", views.change_relation, name="family_change_relation"),
    path("people/<uuid:person_id>/access/", views.person_access, name="family_person_access"),
    path("people/<uuid:person_id>/merge/", views.merge_person, name="family_merge_person"),
    path("requests/<uuid:request_id>/", views.decline_request, name="family_request"),
    path("requests/<uuid:request_id>/approve/", views.approve_request, name="family_request_approve"),
    path("requests/<uuid:request_id>/decline/", views.decline_request, name="family_request_decline"),
    path("merges/<uuid:merge_id>/undo/", views.undo_merge, name="family_undo_merge"),
    path("people/<uuid:person_id>/story/", views.person_story, name="family_person_story"),
    path("families/<uuid:family_id>/", views.family_detail, name="family_unit"),
    path("families/<uuid:family_id>/members/<uuid:person_id>/", views.family_member, name="family_unit_member"),
    path("families/<uuid:family_id>/children/<uuid:person_id>/", views.family_child, name="family_unit_child"),
]
