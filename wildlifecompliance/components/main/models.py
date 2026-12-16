from __future__ import unicode_literals
import logging
from datetime import datetime

from django.db import models
from django.conf import settings
from django.contrib.gis.db.models import MultiPolygonField
from django.db.models.query import QuerySet
from django.core.exceptions import ValidationError
from six import python_2_unicode_compatible
from ledger_api_client.ledger_models import EmailUserRO as EmailUser
import os
from django.utils.translation import gettext_lazy as _
from django.db.models import Q
from django.apps import apps
from django.core.cache import cache
from wildlifecompliance.settings import SO_TYPE_CHOICES
from smart_selects.db_fields import ChainedForeignKey
from django.core.files.base import ContentFile
from dirtyfields import DirtyFieldsMixin
import uuid

from django.conf import settings
from django.core.files.storage import FileSystemStorage
private_storage = FileSystemStorage(location=settings.BASE_DIR+"/private-media/", base_url='/private-media/')

logger = logging.getLogger(__name__)

class SanitiseMixin(models.Model):
    """
    Sanitise models fields
    """

    def save(self, **kwargs):
        from wildlifecompliance.components.main.utils import sanitise_fields
        #sanitise
        exclude = kwargs.pop("exclude_sanitise", []) #fields that should not be subject to full tag removal
        error_on_change = kwargs.pop("error_on_sanitise", []) #fields that should not be modified through tag removal (and should throw and error if they are)
        self = sanitise_fields(self, exclude, error_on_change)
        super(SanitiseMixin, self).save(**kwargs)

    class Meta:
        abstract = True

class RevisionedMixin(SanitiseMixin):
    """
    A model tracked by reversion through the save method.
    """

    def save(self, **kwargs):
        from reversion import revisions

        if kwargs.pop("no_revision", False):
            super(RevisionedMixin, self).save(**kwargs)
        else:
            with revisions.create_revision():
                if "version_user" in kwargs:
                    revisions.set_user(kwargs.pop("version_user", None))
                if "version_comment" in kwargs:
                    revisions.set_comment(kwargs.pop("version_comment", ""))
                super(RevisionedMixin, self).save(**kwargs)

    @property
    def created_date(self):
        from reversion.models import Version
        return Version.objects.get_for_object(self).last().revision.date_created

    @property
    def modified_date(self):
        from reversion.models import Version
        return Version.objects.get_for_object(self).first().revision.date_created

    class Meta:
        abstract = True

@python_2_unicode_compatible
class SystemMaintenance(SanitiseMixin):
    name = models.CharField(max_length=100)
    description = models.TextField()
    start_date = models.DateTimeField()
    end_date = models.DateTimeField()

    def duration(self):
        """ Duration of system maintenance (in mins) """
        return int(
            (self.end_date - self.start_date).total_seconds()/60.
        ) if self.end_date and self.start_date else ''

    duration.short_description = 'Duration (mins)'

    class Meta:
        app_label = 'wildlifecompliance'
        verbose_name_plural = "System maintenance"

    def __str__(self):
        return 'System Maintenance: {} ({}) - starting {}, ending {}'.format(
            self.name, self.description, self.start_date, self.end_date
        )


#TODO does not appear to be in actual use, remove this and all references
@python_2_unicode_compatible
class Sequence(models.Model):

    name = models.CharField(
        verbose_name=_("name"),
        max_length=100,
        primary_key=True,
    )

    last = models.PositiveIntegerField(
        verbose_name=_("last value"),
    )

    class Meta:
        verbose_name = _("sequence")
        verbose_name_plural = _("sequences")

    def __str__(self):
        return "Sequence(name={}, last={})".format(
            repr(self.name), repr(self.last))


class Region(models.Model):
    name = models.CharField(max_length=255, unique=True)
    cddp_name = models.CharField(max_length=255, unique=True)
    head_office = models.BooleanField(default=False)
    #abbreviation = models.CharField(max_length=16, null=True, unique=True)
    #ratis_id = models.IntegerField(default=-1)

    def __str__(self):
        return self.name

    class Meta:
        ordering = ['name']
        app_label = 'wildlifecompliance'
        verbose_name = 'CM_Region'
        verbose_name_plural = 'CM_Regions'


class District(models.Model):
    name = models.CharField(max_length=255, unique=True)
    cddp_name = models.CharField(max_length=255, unique=True)
    #abbreviation = models.CharField(max_length=16, null=True, unique=True)
    region = models.ForeignKey(Region, on_delete=models.PROTECT)
    #ratis_id = models.IntegerField(default=-1)

    def __str__(self):
        return self.name

    class Meta:
        ordering = ['name']
        app_label = 'wildlifecompliance'
        verbose_name = 'CM_District'
        verbose_name_plural = 'CM_Districts'


@python_2_unicode_compatible
class UserAction(models.Model):
    who = models.ForeignKey(EmailUser, null=True, blank=True, on_delete=models.CASCADE)
    when = models.DateTimeField(null=False, blank=False, auto_now_add=True)
    what = models.TextField(blank=False)

    def __str__(self):
        logger.debug('UserAction.__str__()')
        return "{what} ({who} at {when})".format(
            what=self.what,
            who=self.who,
            when=self.when
        )

    class Meta:
        abstract = True
        app_label = 'wildlifecompliance'


class CommunicationsLogEntry(SanitiseMixin):
    COMMUNICATIONS_LOG_TYPE_EMAIL = 'email'
    COMMUNICATIONS_LOG_TYPE_PHONE = 'phone'
    COMMUNICATIONS_LOG_TYPE_MAIL = 'mail'
    COMMUNICATIONS_LOG_TYPE_PERSON = 'person'
    COMMUNICATIONS_LOG_TYPE_FILE = 'file_note'
    TYPE_CHOICES = (
        (COMMUNICATIONS_LOG_TYPE_EMAIL, 'Email'),
        (COMMUNICATIONS_LOG_TYPE_PHONE, 'Phone Call'),
        (COMMUNICATIONS_LOG_TYPE_MAIL, 'Mail'),
        (COMMUNICATIONS_LOG_TYPE_PERSON, 'In Person'),
        (COMMUNICATIONS_LOG_TYPE_FILE, 'File Note')
    )

    to = models.TextField(blank=True, verbose_name="To")
    fromm = models.CharField(max_length=200, blank=True, verbose_name="From")
    cc = models.TextField(blank=True, verbose_name="cc")
    log_type = models.CharField(
        max_length=20,
        choices=TYPE_CHOICES,
        default=COMMUNICATIONS_LOG_TYPE_EMAIL)
    reference = models.CharField(max_length=100, blank=True)
    subject = models.CharField(
        max_length=200,
        blank=True,
        verbose_name="Subject / Description")
    text = models.TextField(blank=True)
    customer = models.ForeignKey(EmailUser, null=True, related_name='+', on_delete=models.CASCADE)
    staff = models.ForeignKey(EmailUser, null=True, related_name='+', on_delete=models.CASCADE)
    created = models.DateTimeField(auto_now_add=True, null=False, blank=False)

    class Meta:
        app_label = 'wildlifecompliance'


class FileExtensionWhitelist(models.Model):

    name = models.CharField(
        max_length=16,
        help_text="The file extension without the dot, e.g. jpg, pdf, docx, etc",
    )
    model = models.CharField(max_length=255, default="all")

    class Meta:
        app_label = "wildlifecompliance"
        unique_together = ("name", "model")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._meta.get_field("model").choices = (
            (
                "all",
                "all",
            ),
        ) + tuple(
            map(
                lambda m: (m, m),
                filter(
                    lambda m: Document
                    in apps.get_app_config("wildlifecompliance").models[m].__bases__,
                    apps.get_app_config("wildlifecompliance").models,
                ),
            )
        )

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        cache.delete(settings.CACHE_KEY_FILE_EXTENSION_WHITELIST)


class SanitiseFileMixin(SanitiseMixin, DirtyFieldsMixin):
    """
    Sanitise file extensions and names
    """
    def auto_generate_file_name(self, extension):
        return "{}_{}_{}.{}".format(self._meta.model_name,uuid.uuid4(),int(datetime.now().timestamp()*100000), extension)

    def save(self, **kwargs):
        from wildlifecompliance.components.main.utils import check_file

        path_to_file = kwargs.pop("path_to_file", None)
        file_content = kwargs.pop("file_content", None)
        storage = kwargs.pop("storage", None)
        file_field = kwargs.pop("file_field", "_file")

        if not hasattr(self, file_field):
            #if no file field is provided, get the first filefield on the model (this mixin is designed to handle one filefield per model, but can multiple can be handled with separate saves)
            for field in self._meta.get_fields():
                if isinstance(field, models.FileField):
                    file_field = field.attname
                    break

        if not path_to_file:
            try:
                #we specify an empty string here so we can substitute our own (NOTE: may be worth changing how this works to just return the path)
                if isinstance(self._meta.get_field(file_field).upload_to,str):
                    path_to_file = self._meta.get_field(file_field).upload_to
                else:
                    path_to_file = self._meta.get_field(file_field).upload_to(self,'')
            except Exception as e:
                print(e)
                path_to_file = None

        if not storage:
            storage = self._meta.get_field(file_field).storage

        if not file_content:
            try:
                file_content = getattr(self, file_field)
            except Exception as e:
                print(e)
                file_content = None

        file_content_exists = True
        try:
            if path_to_file and file_content and storage:
                content_test = file_content.size
        except Exception as e:
            print(e)
            file_content_exists = False

        #if file content does not exist, it does not need to be sanitised
        if not file_content_exists:
            super(SanitiseMixin, self).save(**kwargs)
            return

        if path_to_file and file_content and storage:
            #check file extension
            check_file(file_content, self._meta.model_name)

            #check file size
            if file_content.size > settings.FILE_SIZE_LIMIT_BYTES:
                raise ValidationError(f"File size too large: Max {str(settings.FILE_SIZE_LIMIT_BYTES/1000000)}MB")

            #auto-gen file name
            _, extension = os.path.splitext(str(file_content))
            generated_file_name = self.auto_generate_file_name(extension.replace(".",""))
            setattr(self, file_field, storage.save('{}/{}'.format(path_to_file,generated_file_name), ContentFile(file_content.read())))
        elif file_field in self.get_dirty_fields() and self.get_dirty_fields()[file_field]:
            raise ValidationError("Cannot change file")

        #proceed with general sanitisation and save
        super(SanitiseFileMixin, self).save(**kwargs)

    class Meta:
        abstract = True

@python_2_unicode_compatible
class Document(SanitiseFileMixin):
    name = models.CharField(max_length=255, blank=True,
                            verbose_name='name', help_text='')
    description = models.TextField(blank=True,
                                   verbose_name='description', help_text='')
    uploaded_date = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = 'wildlifecompliance'
        abstract = True

    @property
    def path(self):
        return self.file.path

    @property
    def filename(self):
        return os.path.basename(self.path)

    def __str__(self):
        return self.name or self.filename


# Extensions for Django's QuerySet

def computed_filter(self, **kwargs):
    kwargs['__filter'] = True
    return self.computed_filter_or_exclude(**kwargs)


def computed_exclude(self, **kwargs):
    kwargs['__filter'] = False
    return self.computed_filter_or_exclude(**kwargs)


def computed_filter_or_exclude(self, **kwargs):
    do_filter = kwargs.pop('__filter', True)
    matched_pk_list = [item.pk for item in self for (field, match) in map(
        lambda arg: (arg[0].replace('__in', ''),
                     arg[1] if isinstance(arg[1], (list, QuerySet)) else [arg[
                         1]]
                     ), kwargs.items()
    ) if getattr(item, field) in match]
    return self.filter(pk__in=matched_pk_list) if do_filter else self.exclude(
        pk__in=matched_pk_list)


queryset_methods = {
    'computed_filter': computed_filter,
    'computed_exclude': computed_exclude,
    'computed_filter_or_exclude': computed_filter_or_exclude,
}


for method_name, method in queryset_methods.items():
    setattr(QuerySet, method_name, method)


class TemporaryDocumentCollection(models.Model):
    # input_name = models.CharField(max_length=255, null=True, blank=True)

    class Meta:
        app_label = 'wildlifecompliance'


# temp document obj for generic file upload component
class TemporaryDocument(Document):
    temp_document_collection = models.ForeignKey(
        TemporaryDocumentCollection,
        related_name='documents', on_delete=models.CASCADE)
    _file = models.FileField(max_length=255, storage=private_storage)
    # input_name = models.CharField(max_length=255, null=True, blank=True)

    class Meta:
        app_label = 'wildlifecompliance'


class GlobalSettings(models.Model):
    LICENCE_RENEW_DAYS = 'licence_renew_days'

    keys = (
        ('document_object_disposal_period', 'Document Object Disposal Period'),
        (LICENCE_RENEW_DAYS, 'Licence Renewal Period Days'),
        ('physical_object_disposal_period', 'Physical Object Disposal Period'),
    )

    key = models.CharField(
        max_length=255, choices=keys, blank=False, null=False, unique=True)
    value = models.CharField(max_length=255)

    class Meta:
        app_label = 'wildlifecompliance'
        verbose_name_plural = 'Global Settings'

    def __str__(self):
        return "{}, {}".format(self.key, self.value)


def update_sanction_outcome_word_filename(instance, filename):
    cur_time = datetime.now().strftime('%Y%m%d_%H_%M') 
    new_filename = 'sanction_outcome_template_{}'.format(cur_time)
    return 'sanction_outcome_template/{}.docx'.format(new_filename)


class SanctionOutcomeWordTemplate(models.Model):
    from wildlifecompliance.components.section_regulation.models import Act
    sanction_outcome_type = models.CharField(max_length=30, choices=SO_TYPE_CHOICES, blank=True,)
    act = models.CharField(max_length=30, choices=Act.NAME_CHOICES, blank=True,)
    _file = models.FileField(upload_to=update_sanction_outcome_word_filename, max_length=255, storage=private_storage)
    uploaded_date = models.DateTimeField(auto_now_add=True, editable=False)
    description = models.TextField(blank=True, verbose_name='description', help_text='')

    class Meta:
        app_label = 'wildlifecompliance'
        verbose_name_plural = 'Wildlife Compliance Templates'
        ordering = ['-id']

    def __str__(self):
        return "Version: {}, {}".format(self.id, self._file.name)


class DistrictGIS(models.Model):
    wkb_geometry = MultiPolygonField(srid=4326, blank=True, null=True)
    district_name = models.CharField(max_length=200, blank=True, null=True)
    office = models.CharField(max_length=200, blank=True, null=True)
    object_id = models.PositiveIntegerField(blank=True, null=True)

    class Meta:
        ordering = ['object_id', ]
        app_label = 'wildlifecompliance'

    def __str__(self):
        return "{}: {}".format(self.id, self.district_name)


class RegionGIS(models.Model):
    wkb_geometry = MultiPolygonField(srid=4326, blank=True, null=True)
    region_name = models.CharField(max_length=200, blank=True, null=True)
    office = models.CharField(max_length=200, blank=True, null=True)
    object_id = models.PositiveIntegerField(blank=True, null=True)

    class Meta:
        ordering = ['object_id', ]
        app_label = 'wildlifecompliance'

    def __str__(self):
        return "{}: {}".format(self.id, self.region_name)


class WildlifeSystemPermission(models.Model):
    name = models.CharField(_("name"), max_length=255)
    codename = models.CharField(_("codename"), max_length=100,unique=True)

    class Meta:
        app_label = 'wildlifecompliance'
        verbose_name = _("wildlife system permission")
        verbose_name_plural = _("wildlife system permissions")
        ordering = ["codename"]

    def __str__(self):
        return self.name
    

class WildlifeSystemGroup(models.Model):
    name = models.CharField(_("name"), max_length=150, unique=True)
    permissions = models.ManyToManyField(
        WildlifeSystemPermission,
        verbose_name=_("permissions"),
        blank=True,
    )

    class Meta:
        app_label = 'wildlifecompliance'
        verbose_name = _("wildlife system group")
        verbose_name_plural = _("wildlife system groups")

    def __str__(self):
        return self.name


class WildlifeSystemGroupUser(models.Model):
    group = models.ForeignKey(WildlifeSystemGroup, on_delete=models.PROTECT)
    emailuser = models.ForeignKey(EmailUser, on_delete=models.PROTECT, blank=True, null=True, db_constraint=False)
    active = models.BooleanField(default=True)

    def __str__(self):
        return str(self.group)
    
    class Meta:
        app_label = 'wildlifecompliance'


class ComplianceManagementSystemGroup(models.Model):

    #name = models.CharField(max_length=150, unique=True)
    name = models.CharField(
        max_length=200,
        choices=settings.GROUP_NAME_CHOICES)
    region = models.ForeignKey(Region, null=True, on_delete=models.PROTECT)
    district = ChainedForeignKey(
            District, 
            on_delete=models.PROTECT,
            chained_field='region',
            chained_model_field='region',
            show_all=False,
            null=True,
            )
    group_email = models.CharField(max_length=255, blank=True)

    class Meta:
        app_label = 'wildlifecompliance'
        unique_together = [['name', 'region', 'district']]
        verbose_name = 'CM_Compliance Management System Group'
        verbose_name_plural = 'CM_Compliance Management System Groups'

    def __str__(self):
        return "{}, {}, {}".format(self.get_name_display(), self.region, self.district)

    def get_members(self):
        return [perm.emailuser for perm in self.compliancemanagementsystemgrouppermission_set.exclude(emailuser=None)]

    def get_member_ids(self):
        return list(self.compliancemanagementsystemgrouppermission_set.exclude(emailuser=None).values_list('emailuser_id', flat=True))

    def add_member(self, user):
        ComplianceManagementSystemGroupPermission.objects.create(group=self,emailuser=user)


class ComplianceManagementSystemGroupPermission(models.Model):
    group = models.ForeignKey(ComplianceManagementSystemGroup, on_delete=models.PROTECT)
    emailuser = models.ForeignKey(EmailUser, on_delete=models.PROTECT, blank=True, null=True, db_constraint=False)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = 'wildlifecompliance'

    def __str__(self):
        return str(self.group)
    
class GroupNotFoundError(Exception):
    pass

def get_group_members(workflow_type, region_id=None, district_id=None):
    try:
        
        if workflow_type == 'forward_to_regions':
            return ComplianceManagementSystemGroup.objects.get(name=settings.GROUP_CALL_EMAIL_TRIAGE, region_id=region_id, district_id=district_id).get_members()
        elif workflow_type == 'forward_to_wildlife_protection_branch':
            return ComplianceManagementSystemGroup.objects.get(name=settings.GROUP_CALL_EMAIL_TRIAGE, region=Region.objects.get(head_office=True)).get_members()
        #for any allocations for case/inspection creation, only allow group members regardless of settings
        elif (workflow_type == 'allocate_for_follow_up' or workflow_type == 'allocate_for_case'):
            return ComplianceManagementSystemGroup.objects.get(name=settings.GROUP_OFFICER, region_id=region_id, district_id=district_id).get_members()
        elif workflow_type == 'allocate_for_inspection':
            return ComplianceManagementSystemGroup.objects.get(name=settings.GROUP_INSPECTION_OFFICER, region_id=region_id, district_id=district_id).get_members()
        else:
            if not settings.AUTH_GROUP_REGION_DISTRICT_LOCK_ENABLED:
                if (workflow_type == 'allocate_for_follow_up' or workflow_type == 'allocate_for_case'):
                    id_list = ComplianceManagementSystemGroup.objects.filter(name=settings.GROUP_OFFICER).values_list("id",flat=True)
                    return EmailUser.objects.filter(id__in=ComplianceManagementSystemGroupPermission.objects.filter(group__id__in=id_list).values_list("emailuser",flat=True))
                elif workflow_type == 'allocate_for_inspection':
                    id_list = ComplianceManagementSystemGroup.objects.filter(name=settings.GROUP_INSPECTION_OFFICER).values_list("id",flat=True)
                    return EmailUser.objects.filter(id__in=ComplianceManagementSystemGroupPermission.objects.filter(group__id__in=id_list).values_list("emailuser",flat=True))
            elif settings.SUPER_AUTH_GROUPS_ENABLED:
                if (workflow_type == 'allocate_for_follow_up' or workflow_type == 'allocate_for_case'):
                    id_list = ComplianceManagementSystemGroup.objects.filter(
                        Q(name=settings.GROUP_OFFICER) &
                        (Q(region_id=region_id) | Q(region_id=None))
                    ).values_list("id",flat=True)
                    return EmailUser.objects.filter(id__in=ComplianceManagementSystemGroupPermission.objects.filter(group__id__in=id_list).values_list("emailuser",flat=True))
                elif workflow_type == 'allocate_for_inspection':
                    id_list = ComplianceManagementSystemGroup.objects.filter(
                        Q(name=settings.GROUP_INSPECTION_OFFICER) &
                        (Q(region_id=region_id) | Q(region_id=None))
                    ).values_list("id",flat=True)
                    return EmailUser.objects.filter(id__in=ComplianceManagementSystemGroupPermission.objects.filter(group__id__in=id_list).values_list("emailuser",flat=True))
            #else:
            #    if (workflow_type == 'allocate_for_follow_up' or workflow_type == 'allocate_for_case'):
            #        return ComplianceManagementSystemGroup.objects.get(name=settings.GROUP_OFFICER, region_id=region_id, district_id=district_id).get_members()
            #    elif workflow_type == 'allocate_for_inspection':
            #        return ComplianceManagementSystemGroup.objects.get(name=settings.GROUP_INSPECTION_OFFICER, region_id=region_id, district_id=district_id).get_members()
    except ComplianceManagementSystemGroup.DoesNotExist:
        #raise GroupNotFoundError(f"Error: Group not found \n Please generate a group for the selected Region and District in admin settings")
        return EmailUser.objects.none()


class JobQueue(models.Model):
    STATUS = (
       (0, 'Pending'),
       (1, 'Running'),
       (2, 'Completed'),
       (3, 'Failed'),
    )

    job_cmd = models.CharField(max_length=1000, null=True, blank=True)
    system_id = models.CharField(max_length=4, null=True, blank=True)
    status = models.SmallIntegerField(choices=STATUS, default=0) 
    parameters_json = models.JSONField(null=True, blank=True)
    processed_dt = models.DateTimeField(default=None,null=True, blank=True )
    user = models.IntegerField(blank=True, null=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = 'wildlifecompliance'
        
    def __str__(self):
        return self.job_cmd  

import reversion
reversion.register(SystemMaintenance, follow=[])
reversion.register(Region, follow=[])
reversion.register(CommunicationsLogEntry, follow=[])
reversion.register(TemporaryDocumentCollection, follow=['documents'])
reversion.register(TemporaryDocument, follow=[])
reversion.register(GlobalSettings, follow=[])
reversion.register(SanctionOutcomeWordTemplate, follow=[])

