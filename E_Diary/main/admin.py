from django.contrib import admin
from .models import *

# Register your models here.

@admin.register(Case)
class CaseAdmin(admin.ModelAdmin):
    list_display = ('case_type', 'case_number', 'case_year', 'party_1', 'party_2', 'court', 'shelf_box_id', 'mediation_status', 'mediation_next_date', 'mediation_referred_date', 'disposed')
    list_filter = ('disposed', 'court_level', 'jurisdiction', 'mediation_status')
    search_fields = ('case_number', 'party_1', 'party_2', 'case_type', 'shelf_box_id')

@admin.register(DiaryEntry)
class DiaryEntryAdmin(admin.ModelAdmin):
    list_display = ('case', 'previous_date', 'next_date', 'entry_type', 'stage', 'advocate', 'created_at')
    list_filter = ('entry_type', 'stage', 'previous_date', 'next_date')
    search_fields = ('case__case_number', 'case__party_1', 'case__party_2', 'business')

@admin.register(CauseListEntry)
class CauseListEntryAdmin(admin.ModelAdmin):
    list_display = ('date', 'case', 'list_i', 'list_ii')
    list_filter = ('date',)
    search_fields = ('case__case_number',)

@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ('user', 'role', 'phone')
    list_filter = ('role',)
    search_fields = ('user__username', 'user__first_name', 'user__last_name')

@admin.register(CourtHallIncharge)
class CourtHallInchargeAdmin(admin.ModelAdmin):
    list_display = ('date', 'court', 'court_hall', 'is_incharge')
    list_filter = ('date', 'court')
    search_fields = ('court_hall',)

@admin.register(JudgeOnLeave)
class JudgeOnLeaveAdmin(admin.ModelAdmin):
    list_display = ('date', 'court', 'court_hall', 'is_on_leave')
    list_filter = ('date', 'court')
    search_fields = ('court_hall',)
@admin.register(SiteSetting)
class SiteSettingAdmin(admin.ModelAdmin):
    list_display = ('key', 'value')
    search_fields = ('key',)

class OutgoingMessageAdmin(admin.ModelAdmin):
    list_display = ('chat_id', 'text', 'created_at', 'sent', 'sent_at')
    list_filter = ('sent',)
    search_fields = ('chat_id',)
