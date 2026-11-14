from django.urls import path

from . import views

urlpatterns = [
    path("tree/", views.get_tree, name="family_tree"),
    path("people/", views.add_person, name="family_add_person"),
    path("people/<uuid:person_id>/", views.person_detail, name="family_person"),
    path("invites/", views.invites, name="family_invites"),
    path("invites/<str:token>/", views.invite_detail, name="family_invite"),
    path("invites/<str:token>/accept/", views.accept_invite, name="family_invite_accept"),
    path("members/search/", views.search_members, name="family_member_search"),
    path("people/<uuid:person_id>/link-account/", views.link_account, name="family_link_account"),
    path("people/<uuid:person_id>/relation/", views.change_relation, name="family_change_relation"),
    path("people/<uuid:person_id>/story/", views.person_story, name="family_person_story"),
    path("families/<uuid:family_id>/", views.family_detail, name="family_unit"),
    path("families/<uuid:family_id>/members/<uuid:person_id>/", views.family_member, name="family_unit_member"),
    path("families/<uuid:family_id>/children/<uuid:person_id>/", views.family_child, name="family_unit_child"),
]
