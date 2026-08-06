from django.urls import path
from . import views

urlpatterns = [
    path('', views.dashboard, name='dashboard'),
    path('trigger-sync/', views.trigger_sync, name='trigger_sync'),
    path('sync-status/<str:task_id>/', views.sync_status, name='sync_status'),
    path('blocks/', views.blocks_list, name='blocks_list'),
    path('blocks/<int:block_id>/', views.block_detail, name='block_detail'),
    path('blocks/<int:pk>/edit/', views.block_edit, name='block_edit'),
    path('blocks/<int:pk>/edit/sections/', views.block_section_edit, name='block_section_edit'),
    path('blocks/<int:pk>/edit/sections/reset/', views.block_section_reset_confirm, name='block_section_reset_confirm'),
    path('blocks/<int:block_pk>/edit/details/', views.block_detail_edit, name='block_detail_edit'),
    path('blocks/<int:block_pk>/b-races/add/', views.brace_add, name='brace_add'),
    path('blocks/<int:block_pk>/b-races/<int:pk>/edit/', views.brace_edit, name='brace_edit'),
    path('blocks/<int:block_pk>/b-races/<int:pk>/delete/', views.brace_delete, name='brace_delete'),
    path('blocks/compare/', views.block_compare, name='block_compare'),
    path('blocks/new/', views.block_create, name='block_create'),
]
