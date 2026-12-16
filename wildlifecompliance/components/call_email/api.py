import json
import operator
import traceback
from functools import reduce
from django.db.models import Q, Func, FloatField, Value
from django.db import transaction
from django.http import HttpResponse
from django.core.exceptions import ValidationError

from wildlifecompliance import settings
from rest_framework import viewsets, serializers, status, filters, mixins
from rest_framework.decorators import (
    action,
    renderer_classes,
)
from rest_framework.response import Response
from rest_framework.renderers import JSONRenderer
from ledger_api_client.ledger_models import EmailUserRO as EmailUser, Address
from datetime import datetime, timedelta
from django.urls import reverse
from django.shortcuts import redirect
from wildlifecompliance.components.main.api import save_location
from wildlifecompliance.components.main.process_document import process_generic_document
from wildlifecompliance.components.main.email import prepare_mail
from wildlifecompliance.components.main.models import ComplianceManagementSystemGroup
from wildlifecompliance.components.users.api import generate_dummy_email
from wildlifecompliance.helpers import is_internal, is_compliance_management_user
from wildlifecompliance.components.call_email.models import (
    CallEmail,
    Classification,
    CallType,
    WildcareSpeciesType,
    WildcareSpeciesSubType,
    Location,
    ComplianceFormDataRecord,
    ReportType,
    Referrer,
    CallEmailUserAction,
    MapLayer,
    CallEmailLogEntry,
    )
from wildlifecompliance.components.call_email.serializers import (
    CallEmailSerializer,
    ClassificationSerializer,
    CallEmailLogEntrySerializer,
    LocationSerializer,
    LocationSerializer,
    ReportTypeSerializer,
    SaveCallEmailSerializer,
    CreateCallEmailSerializer,
    ReportTypeSchemaSerializer,
    ReferrerSerializer,
    LocationSerializerOptimized,
    EmailUserSerializer,
    SaveEmailUserSerializer,
    MapLayerSerializer,
    CallEmailDatatableSerializer,
    SaveUserAddressSerializer,
    CallEmailAllocatedGroupSerializer,
    UpdateAssignedToIdSerializer,
    CallEmailUserActionSerializer
    )

from rest_framework_datatables.pagination import DatatablesPageNumberPagination
from rest_framework_datatables.filters import DatatablesFilterBackend
from wildlifecompliance.components.call_email.email import send_mail
from django.db.models.functions import Concat


class CallEmailFilterBackend(DatatablesFilterBackend):

    def filter_queryset(self, request, queryset, view):

        total_count = queryset.count()
        status_filter = request.GET.get('status_description')
        classification_filter = request.GET.get('classification_description')
        date_from = request.GET.get('date_from')
        date_to = request.GET.get('date_to')
        search_text = request.GET.get('search[value]')

        if search_text:
            search_text = search_text.lower()

            email_user_ids = list(EmailUser.objects.annotate(
                    full_name=Concat(
                        'first_name',
                        Value(' '),
                        'last_name'
                    ),
                    legal_full_name=Concat(
                        'legal_first_name',
                        Value(' '),
                        'legal_last_name'
                    ),
                ).filter(
                    Q(email__icontains=search_text) |
                    Q(first_name__icontains=search_text) |
                    Q(last_name__icontains=search_text) |
                    Q(full_name__icontains=search_text) |
                    Q(legal_first_name__icontains=search_text) |
                    Q(legal_last_name__icontains=search_text) |
                    Q(legal_full_name__icontains=search_text) 
                ).values_list('id', flat=True))

            search_text_callemail_ids = list(CallEmail.objects.filter(
                Q(number__icontains=search_text) |
                Q(status__icontains=search_text) |
                Q(classification__name__icontains=search_text) |
                Q(caller__icontains=search_text) |
                Q(wildcare_species_sub_type__species_sub_name__icontains=search_text) |
                Q(assigned_to_id__in=email_user_ids)
            ).values_list('id', flat=True))

            queryset = queryset.filter(id__in=search_text_callemail_ids).distinct()

        status_filter = status_filter.lower() if status_filter else 'all'
        if status_filter != 'all':
            queryset = queryset.filter(status=status_filter)

        classification_filter = classification_filter.lower() if classification_filter else 'all'
        if classification_filter != 'all':
            queryset = queryset.filter(classification__name=classification_filter)

        if date_from:
            queryset = queryset.filter(lodged_on__gte=date_from)
        if date_to:
            date_to = datetime.strptime(date_to, '%Y-%m-%d') + timedelta(days=1)
            queryset = queryset.filter(lodged_on__lte=date_to)

        # override queryset ordering, required because the ordering is usually handled
        # in the super call, but is then clobbered by the custom queryset joining above
        # also needed to disable ordering for all fields for which data is not an
        # CallEmail model field, as property functions will not work with order_by
        
        fields = self.get_fields(request)
        ordering = self.get_ordering(request, view, fields)
        if len(ordering):
            for num, item in enumerate(ordering):
                if item == 'status__name':
                    ordering.pop(num)
                    ordering.insert(num, 'status')
                if item == '-status__name':
                    ordering.pop(num)
                    ordering.insert(num, '-status')

            queryset = queryset.order_by(*ordering)
        else:
            queryset = queryset.order_by('-number')

        setattr(view, '_datatables_total_count', total_count)
        return queryset


class CallEmailPaginatedViewSet(viewsets.ReadOnlyModelViewSet):
    filter_backends = (CallEmailFilterBackend,)
    pagination_class = DatatablesPageNumberPagination
    queryset = CallEmail.objects.none()
    serializer_class = CallEmailDatatableSerializer
    page_size = 10
    
    def get_queryset(self):
        if is_compliance_management_user(self.request): 
            return CallEmail.objects.all()
        return CallEmail.objects.none()

    @action(detail=False, methods=['GET', ])
    def get_paginated_datatable(self, request, *args, **kwargs):
        queryset = self.get_queryset()
        queryset = self.filter_queryset(queryset)
        result_page = self.paginator.paginate_queryset(queryset, request)
        serializer = CallEmailDatatableSerializer(
            result_page, many=True, context={'request': request})
        return self.paginator.get_paginated_response(serializer.data)


class CallEmailViewSet(viewsets.GenericViewSet, mixins.CreateModelMixin, mixins.RetrieveModelMixin):
    queryset = CallEmail.objects.all()
    serializer_class = CallEmailSerializer

    def get_queryset(self):
        if is_compliance_management_user(self.request):
            return CallEmail.objects.all()
        return CallEmail.objects.none()

    @action(detail=False, methods=['GET', ])
    def optimised(self, request, *args, **kwargs):
        queryset = self.get_queryset().exclude(location__isnull=True)

        filter_status = request.query_params.get('status', '')
        filter_status = '' if filter_status.lower() == 'all' else filter_status
        filter_classification = request.query_params.get('classification', '')
        filter_classification = '' if filter_classification.lower() == 'all' else filter_classification
        filter_lodged_from = request.query_params.get('lodged_from', '')
        filter_lodged_to = request.query_params.get('lodged_to', '')

        q_list = []
        if filter_status:
            q_list.append(Q(status__exact=filter_status))
        if filter_classification:
            q_list.append(Q(classification__exact=filter_classification))
        if filter_lodged_from:
            date_from = datetime.strptime(filter_lodged_from, '%Y-%m-%d')
            q_list.append(Q(lodged_on__gte=date_from))
        if filter_lodged_to:
            date_to = datetime.strptime(filter_lodged_to, '%Y-%m-%d')
            q_list.append(Q(lodged_on__lte=date_to))

        queryset = queryset.filter(reduce(operator.and_, q_list)) if len(q_list) else queryset

        data = queryset.annotate(
            lat=Func("location__wkb_geometry", function="ST_Y", output_field=FloatField()),
            lon=Func("location__wkb_geometry", function="ST_X", output_field=FloatField()),
        ).values(
            'id',
            'lat',
            'lon',
        )
        return Response(data)
    
    @action(detail=False, methods=['GET', ])
    def datatable_list(self, request, *args, **kwargs):
        try:
            qs = self.get_queryset()
            serializer = CallEmailDatatableSerializer(
                qs, many=True, context={'request': request})
            return Response(serializer.data)
        except serializers.ValidationError:
            print(traceback.print_exc())
            raise
        
        except Exception as e:
            print(traceback.print_exc())
            raise serializers.ValidationError("Internal System Error")

    @action(detail=False, methods=['GET', ])    
    def status_choices(self, request, *args, **kwargs):
        res_obj = [] 
        for choice in CallEmail.STATUS_CHOICES:
            # restrict CallEmail status choices
            if choice[0] in settings.CALL_EMAIL_AVAILABLE_STATUS_VALUES:
                res_obj.append({'id': choice[0], 'display': choice[1]});
        res_json = json.dumps(res_obj)
        return HttpResponse(res_json, content_type='application/json')

    @action(detail=False, methods=['GET', ])
    def entangled_choices(self, request, *args, **kwargs):
        res_obj = []
        for choice in CallEmail.ENTANGLED_CHOICES:
            res_obj.append({'id': choice[0], 'display': choice[1]})
        res_json = json.dumps(res_obj)
        return HttpResponse(res_json, content_type='application/json')

    @action(detail=False, methods=['GET', ])
    def gender_choices(self, request, *args, **kwargs):
        res_obj = []
        for choice in CallEmail.GENDER_CHOICES:
            res_obj.append({'id': choice[0], 'display': choice[1]})
        res_json = json.dumps(res_obj)
        return HttpResponse(res_json, content_type='application/json')

    @action(detail=False, methods=['GET', ])
    def baby_kangaroo_choices(self, request, *args, **kwargs):
        res_obj = []
        for choice in CallEmail.BABY_KANGAROO_CHOICES:
            res_obj.append({'id': choice[0], 'display': choice[1]});
        res_json = json.dumps(res_obj)
        return HttpResponse(res_json, content_type='application/json')

    @action(detail=False, methods=['GET', ])
    def age_choices(self, request, *args, **kwargs):
        res_obj = []
        for choice in CallEmail.AGE_CHOICES:
            res_obj.append({'id': choice[0], 'display': choice[1]});
        res_json = json.dumps(res_obj)
        return HttpResponse(res_json, content_type='application/json')

    @action(detail=True, methods=['GET', ])
    @renderer_classes((JSONRenderer,))
    def get_allocated_group(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            serializer = CallEmailAllocatedGroupSerializer(instance)

            return Response(serializer.data)
        except serializers.ValidationError:
            print(traceback.print_exc())
            raise
        
        except Exception as e:
            print(traceback.print_exc())
            raise serializers.ValidationError("Internal System Error")

    @action(detail=True, methods=['post'])
    @renderer_classes((JSONRenderer,))
    def form_data(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            
            ComplianceFormDataRecord.process_form(
                request,
                instance,
                request.data.get('renderer_data'),
                action=ComplianceFormDataRecord.ACTION_TYPE_ASSIGN_VALUE
            )
            return redirect(reverse('external'))
        
        except ValidationError as e:
            raise serializers.ValidationError(repr(e.error_dict))
        except Exception as e:
            print(traceback.print_exc())
        raise serializers.ValidationError(str(e))
    
    @action(detail=True, methods=['POST'])
    @renderer_classes((JSONRenderer,))
    def process_renderer_document(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            returned_data = process_generic_document(request, instance)
            if returned_data:
                return Response(returned_data)
            else:
                return Response()

        except serializers.ValidationError:
            print(traceback.print_exc())
            raise
        except ValidationError as e:
            if hasattr(e, 'error_dict'):
                raise serializers.ValidationError(repr(e.error_dict))
            else:
                raise serializers.ValidationError(repr(e[0]))
        except Exception as e:
            print(traceback.print_exc())
            raise serializers.ValidationError("Internal System Error")

    @action(detail=True, methods=['POST'])
    @renderer_classes((JSONRenderer,))
    def process_comms_log_document(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            returned_data = process_generic_document(request, instance, document_type='comms_log')
            if returned_data:
                return Response(returned_data)
            else:
                return Response()

        except serializers.ValidationError:
            print(traceback.print_exc())
            raise
        except ValidationError as e:
            if hasattr(e, 'error_dict'):
                raise serializers.ValidationError(repr(e.error_dict))
            else:
                raise serializers.ValidationError(repr(e[0]))
        except Exception as e:
            print(traceback.print_exc())
            raise serializers.ValidationError("Internal System Error")

    @action(detail=True, methods=['GET', ])
    def action_log(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            qs = instance.action_logs.all()
            serializer = CallEmailUserActionSerializer(qs, many=True)
            return Response(serializer.data)
        except serializers.ValidationError:
            print(traceback.print_exc())
            raise
        
        except Exception as e:
            print(traceback.print_exc())
            raise serializers.ValidationError("Internal System Error")

    @action(detail=True, methods=['GET', ])
    def comms_log(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            qs = instance.comms_logs.all()
            serializer = CallEmailLogEntrySerializer(qs, many=True)
            return Response(serializer.data)
        except serializers.ValidationError:
            print(traceback.print_exc())
            raise
        
        except Exception as e:
            print(traceback.print_exc())
            raise serializers.ValidationError("Internal System Error")
    
        
    @action(detail=True, methods=['POST', ])
    @renderer_classes((JSONRenderer,))
    def add_comms_log(self, request, workflow=False, *args, **kwargs):
        try:
            with transaction.atomic():
                instance = self.get_object()
                request_data = {k: v for k, v in request.data.items() if k != 'files'}
                request_data['call_email'] = u'{}'.format(instance.id)
                if request_data.get('comms_log_id'):
                    comms_instance = CallEmailLogEntry.objects.get(id=request_data.get('comms_log_id'))
                    serializer = CallEmailLogEntrySerializer(comms_instance, data=request_data)
                else:
                    serializer = CallEmailLogEntrySerializer(data=request_data)
                serializer.is_valid(raise_exception=True)
                comms = serializer.save()
                # Save the files
                for f in request.FILES:
                    document = comms.documents.create()
                    document.name = str(request.FILES[f])
                    document._file = request.FILES[f]
                    document.save()
                # End Save Documents

                if workflow:
                    return comms
                else:
                    return Response(serializer.data)
        except serializers.ValidationError:
            print(traceback.print_exc())
            raise
        except ValidationError as e:
            print(traceback.print_exc())
            raise serializers.ValidationError(e)
        except Exception as e:
            print(traceback.print_exc())
            raise serializers.ValidationError("Internal System Error")

        
    def create(self, request, *args, **kwargs):
        try:

            if not is_compliance_management_user(self.request):
                return Response(
                    "user not authorised to create call email",
                    status=status.HTTP_401_UNAUTHORIZED,
                    )

            with transaction.atomic():
                request_data = request.data
                # Create location then include in request to create new Call/Email
                returned_location = None

                if (
                    request_data.get('location', {}).get('geometry', {}).get('coordinates', {}) or
                    request_data.get('location', {}).get('properties', {}).get('postcode', {}) or
                    request_data.get('location', {}).get('properties', {}).get('details', {})
                ):
                    location_request_data = request.data.get('location')
                    returned_location = save_location(location_request_data)
                    if returned_location:
                        request_data.update({'location_id': returned_location.get('id')})

                serializer = CreateCallEmailSerializer(data=request_data, partial=True)
                serializer.is_valid(raise_exception=True)
                if serializer.is_valid():
                    new_instance = serializer.save()
                    # set allocated group
                    new_instance.allocated_group = ComplianceManagementSystemGroup.objects.get(name=settings.GROUP_VOLUNTEER)
                    new_instance.save()
                    new_instance.log_user_action(
                            CallEmailUserAction.ACTION_CREATE_CALL_EMAIL.format(
                            new_instance.number), request)
                    new_returned = CallEmailSerializer(instance=new_instance, context={'request': request}).data
                    # Ensure classification_id and report_type_id is returned for Vue template evaluation
                    new_returned.update({'report_type_id': request_data.get('report_type_id')})
                    if request_data.get('location'):
                        new_returned.update({'location_id': request_data.get('location').get('id')})

                    if request.data.get('renderer_data'):
                    # option required for duplicated Call/Emails
                        ComplianceFormDataRecord.process_form(
                            request,
                            new_instance,
                            request.data.get('renderer_data'),
                            action=ComplianceFormDataRecord.ACTION_TYPE_ASSIGN_VALUE
                        )

                        # Serializer returns CallEmail.data for HTTP response
                        duplicate = CallEmailSerializer(instance=new_instance, context={'request': request})
                        headers = self.get_success_headers(duplicate.data)
                        duplicate.data.update({'report_type_id': request_data.get('report_type_id')})

                        if request_data.get('location'):
                            duplicate.data.update({'location_id': request_data.get('location').get('id')})
                        return Response(
                            duplicate.data,
                            status=status.HTTP_201_CREATED,
                            headers=headers
                            )
                    else:
                        headers = self.get_success_headers(serializer.data)
                        return Response(
                            new_returned,
                            status=status.HTTP_201_CREATED,
                            headers=headers
                        )
        except serializers.ValidationError:
            print(traceback.print_exc())
            raise
        
        except Exception as e:
            print(traceback.print_exc())
            raise serializers.ValidationError("Internal System Error")
    
    @action(detail=True, methods=['POST', ])
    def call_email_save_person(self, request, *args, **kwargs):
        call_email_instance = self.get_object()

        try:
            with transaction.atomic():
                #####
                # Email user
                #####
                email_user_id_requested = request.data.get('email_user', {}).get('id', {})
                email_address = request.data.get('email_user', {}).get('email', '')
                if not email_address:
                    first_name = request.data.get('email_user', {}).get('first_name', '')
                    last_name = request.data.get('email_user', {}).get('last_name', '')
                    email_address = generate_dummy_email(first_name, last_name)

                if email_user_id_requested:
                    email_user_instance = EmailUser.objects.get(id=email_user_id_requested)
                    email_user_instance.email = email_address
                else:
                    email_user_instance = EmailUser.objects.create_user(email_address, '')
                    request.data['email_user'].update({'email': email_address})

                email_user_serializer = SaveEmailUserSerializer(
                    email_user_instance,
                    data=request.data['email_user'],
                    partial=True)

                if email_user_serializer.is_valid(raise_exception=True):
                    email_user_serializer.save()

                    #####
                    # Residential address
                    #####
                    # UPDATE user_id of residential address in order to save the residential address
                    request.data['email_user']['residential_address'].update({'user_id': email_user_serializer.data['id']})
                    residential_address_id_requested = request.data.get('email_user', {}).get('residential_address', {}).get('id', {})
                    if residential_address_id_requested:
                        residential_address_instance = Address.objects.get(id=residential_address_id_requested)
                        address_serializer = SaveUserAddressSerializer(
                            instance=residential_address_instance,
                            data=request.data['email_user']['residential_address'],
                            partial=True)
                    else:
                        address_serializer = SaveUserAddressSerializer(
                            data=request.data['email_user']['residential_address'],
                            partial=True)
                    if address_serializer.is_valid(raise_exception=True):
                        address_serializer.save()

                    # Update relation between email_user and residential_address
                    request.data['email_user'].update({'residential_address_id': address_serializer.data['id']})
                    email_user = EmailUser.objects.get(id=email_user_serializer.instance.id)
                    email_user_serializer = SaveEmailUserSerializer(email_user, request.data['email_user'])
                    if email_user_serializer.is_valid():
                        email_user_serializer.save()

                    # Update relation between call_email and email_user
                    request.data.update({'email_user_id': email_user_serializer.data['id']})
                    call_email_serializer = SaveCallEmailSerializer(call_email_instance, data=request.data)
                    if call_email_serializer.is_valid():
                        call_email_serializer.save()
                        call_email_instance.log_user_action(
                            CallEmailUserAction.ACTION_PERSON_SEARCH.format(
                            call_email_instance.number), request)

            # Reload data via serializer
            email_user = EmailUser.objects.get(id=email_user_serializer.instance.id)
            email_user_serializer = SaveEmailUserSerializer(email_user)
            return Response(
                email_user_serializer.data,
                status=status.HTTP_201_CREATED,
                headers=self.get_success_headers(email_user_serializer.data)
            )

        except serializers.ValidationError:
            print(traceback.print_exc())
            raise
        
        except Exception as e:
            print(traceback.print_exc())
            raise serializers.ValidationError("Internal System Error")

    @action(detail=True, methods=['POST', ])
    @renderer_classes((JSONRenderer,))
    def draft(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer_data, headers = self.common_save(instance, request, draft=True)
        return Response(
                        serializer_data,
                        status=status.HTTP_201_CREATED,
                        headers=headers
                    )

    def update(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer_data, headers = self.common_save(instance, request)
        return Response(
                        serializer_data,
                        status=status.HTTP_201_CREATED,
                        headers=headers
                    )

    def common_save(self, instance, request, draft=False):
        try:
            with transaction.atomic():

                if not instance.can_user_action(request.user.id): #to reach here user has access to record via qs but cannot edit
                    raise serializers.ValidationError(f"User not authorised to edit record (Number: [{instance.number}] Status: [{instance.status}] With Group: [{instance.allocated_group.name if instance.allocated_group else None}])")

                if instance.status == CallEmail.STATUS_CLOSED:
                    raise serializers.ValidationError(f"Record closed and cannot be edited.")

                request_data = request.data

                if (
                    request_data.get('location', {}).get('geometry', {}).get('coordinates', {}) or
                    request_data.get('location', {}).get('properties', {}).get('postcode', {}) or
                    request_data.get('location', {}).get('properties', {}).get('details', {})
                ):
                    location_request_data = request.data.get('location')
                    returned_location = save_location(location_request_data)
                    if returned_location:
                        request_data.update({'location_id': returned_location.get('id')})

                if request_data.get('renderer_data'):
                    self.form_data(request)

                if instance.report_type and 'report_type_id' in request.data.keys() and not request.data.get('report_type_id'):
                        del request.data['report_type_id']

                serializer = SaveCallEmailSerializer(instance, data=request_data, context={'draft': draft})
                serializer.is_valid(raise_exception=True)
                if serializer.is_valid():
                    saved_instance = serializer.save()
                    instance.log_user_action(
                        CallEmailUserAction.ACTION_SAVE_CALL_EMAIL_.format(
                        instance.number), request)
                    headers = self.get_success_headers(serializer.data)
                    return_serializer = CallEmailSerializer(instance=saved_instance, context={'request': request})
                    return return_serializer.data, headers
                    
        except serializers.ValidationError:
            print(traceback.print_exc())
            raise
        
        except Exception as e:
            print(traceback.print_exc())
            raise serializers.ValidationError("Internal System Error")

    @action(detail=True, methods=['POST', ])
    @renderer_classes((JSONRenderer,))
    def workflow_action(self, request, *args, **kwargs):
        try:
            with transaction.atomic():

                instance = self.get_object()

                if not instance.can_user_action(request.user.id): #to reach here user has access to record via qs but cannot edit
                    raise serializers.ValidationError(f"User not authorised to update record (Number: [{instance.number}] Status: [{instance.status}] With Group: [{instance.allocated_group.name if instance.allocated_group else None}])")

                if instance.status == CallEmail.STATUS_CLOSED:
                    raise serializers.ValidationError(f"Record already closed.")
                
                comms_log_id = request.data.get('call_email_comms_log_id')
                if comms_log_id and comms_log_id != 'null':
                    workflow_entry = instance.comms_logs.get(
                            id=comms_log_id)
                else:
                    workflow_entry = self.add_comms_log(request, workflow=True)

                # Set CallEmail status depending on workflow type
                workflow_type = request.data.get('workflow_type')
                instance.assigned_to_id = None if not request.data.get('assigned_to_id') else request.data.get('assigned_to_id')
                instance.inspection_type_id = None if not request.data.get('inspection_type_id') else request.data.get('inspection_type_id')
                instance.case_priority_id = None if not request.data.get('case_priority_id') else request.data.get('case_priority_id')
                # should be set by back end
                instance.advice_details = None if not request.data.get('advice_details') else request.data.get('advice_details')

                if workflow_type == 'forward_to_regions':
                    instance.forward_to_regions(request)
                elif workflow_type == 'forward_to_wildlife_protection_branch':
                    instance.forward_to_wildlife_protection_branch(request)
                elif workflow_type == 'allocate_for_follow_up':
                    instance.allocate_for_follow_up(request)
                elif workflow_type == 'allocate_for_inspection':
                    instance.allocate_for_inspection(request)
                elif workflow_type == 'allocate_for_case':
                    instance.allocate_for_case(request)
                elif workflow_type == 'close':
                    instance.close(request)
                elif workflow_type == 'offence':
                    instance.add_offence(request)
                elif workflow_type == 'sanction_outcome':
                    instance.add_sanction_outcome(request)

                if request.data.get('referrers_selected'):
                    instance.add_referrers(request)

                instance.save()

                if workflow_type == 'close':
                    email_data = prepare_mail(request=request, instance=instance, workflow_entry=workflow_entry, 
                            send_mail=send_mail, recipient_id=[request.user.id,], email_type="close")
                elif workflow_type in ['forward_to_regions', 'forward_to_wildlife_protection_branch']:
                    email_data = prepare_mail(request=request, instance=instance, workflow_entry=workflow_entry, send_mail=send_mail)
                elif workflow_type in ['offence', 'sanction_outcome']:
                    email_data = prepare_mail(request=request, instance=instance, workflow_entry=workflow_entry, send_mail=send_mail, recipient_id=[request.user.id,])
                elif workflow_type in ['allocate_for_follow_up', 'allocate_for_inspection', 'allocate_for_case']:
                    email_data = prepare_mail(request=request, instance=instance, workflow_entry=workflow_entry, send_mail=send_mail, recipient_id=[instance.assigned_to.id,])

                serializer = CallEmailLogEntrySerializer(instance=workflow_entry, data=email_data, partial=True)
                serializer.is_valid(raise_exception=True)
                if serializer.is_valid():
                    serializer.save()
                    return_serializer = CallEmailSerializer(instance=instance, 
                            context={'request': request}
                            ) 
                    headers = self.get_success_headers(return_serializer.data)
                    return Response(
                            return_serializer.data, 
                            status=status.HTTP_201_CREATED,
                            headers=headers
                            )
        except serializers.ValidationError:
            print(traceback.print_exc())
            raise
        
        except Exception as e:
            print(traceback.print_exc())
            raise serializers.ValidationError("Internal System Error")

    @action(detail=True, methods=['POST', ])
    @renderer_classes((JSONRenderer,))
    def update_assigned_to_id(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            serializer = None

            validation_serializer = CallEmailSerializer(instance, context={'request': request})
            user_in_group = validation_serializer.data.get('user_in_group')

            if request.data.get('current_user') and user_in_group:
                serializer = UpdateAssignedToIdSerializer(
                        instance=instance,
                        data={
                            'assigned_to_id': request.user.id,
                            }
                        )
            elif user_in_group:
                serializer = UpdateAssignedToIdSerializer(instance=instance, data=request.data)
            
            if serializer:
                serializer.is_valid(raise_exception=True)
                if serializer.is_valid():
                    serializer.save()
                    return_serializer = CallEmailSerializer(instance=instance,
                            context={'request': request}
                            )
                    headers = self.get_success_headers(return_serializer.data)
                    return Response(
                            return_serializer.data, 
                            status=status.HTTP_201_CREATED,
                            headers=headers
                            )
            else:
                return Response(validation_serializer.data, 
                                status=status.HTTP_201_CREATED
                                )
        except serializers.ValidationError:
            print(traceback.print_exc())
            raise
        
        except Exception as e:
            print(traceback.print_exc())
            raise serializers.ValidationError("Internal System Error")

class ClassificationViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Classification.objects.none()
    serializer_class = ClassificationSerializer

    def get_queryset(self):
        if is_compliance_management_user(self.request):
            return Classification.objects.all()
        return Classification.objects.none()

    @action(detail=False, methods=['GET', ])    
    def classification_choices(self, request, *args, **kwargs):
        res_obj = [] 
        for choice in Classification.objects.all():
            res_obj.append({'id': choice.id, 'display': choice.get_name_display()})
        res_json = json.dumps(res_obj)
        return HttpResponse(res_json, content_type='application/json')


class LOVCollectionViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = CallEmail.objects.none()
    serializer_class = CallEmailSerializer

    def get_queryset(self):
        if is_compliance_management_user(self.request):
            return CallEmail.objects.all()
        return CallEmail.objects.none()

    @action(detail=False, methods=['GET', ])    
    def lov_collection_choices(self, request, *args, **kwargs):
        classification_types = [] 
        for choice in Classification.objects.all():
            classification_types.append({
                'id': choice.id, 
                'display': choice.get_name_display()
                })
        call_type_choices = []
        for choice in CallType.objects.all().order_by('call_type_index'):
            call_type_choices.append({
                'id': choice.id, 
                'display': choice.name,
                'all_wildcare_species': choice.all_wildcare_species
                })
        wildcare_species_types = []
        for choice in WildcareSpeciesType.objects.all():
            wildcare_species_types.append({
                'id': choice.id,
                'display': choice.species_name,
                'call_type_id': choice.call_type_id,
                'check_pinky_joey': choice.check_pinky_joey,
                'show_species_name_textbox' : choice.show_species_name_textbox,
                })
        wildcare_species_sub_types = []
        for choice in WildcareSpeciesSubType.objects.all():
            wildcare_species_sub_types.append({
                'id': choice.id,
                'display': choice.species_sub_name,
                'wildcare_species_type_id': choice.wildcare_species_type_id
                })
        age_choices = []
        for choice in CallEmail.AGE_CHOICES:
            age_choices.append({
                'id': choice[0], 
                'display': choice[1]
                })
        gender_choices = []
        for choice in CallEmail.GENDER_CHOICES:
            gender_choices.append({
                'id': choice[0], 
                'display': choice[1]
                })
        baby_kangaroo_choices = []
        for choice in CallEmail.BABY_KANGAROO_CHOICES:
            baby_kangaroo_choices.append({
                'id': choice[0], 
                'display': choice[1]
                })
        entangled_choices = []
        for choice in CallEmail.ENTANGLED_CHOICES:
            entangled_choices.append({
                'id': choice[0], 
                'display': choice[1]
                })

        res_json = {
        "classification_types": classification_types,
        "call_type_choices": call_type_choices,
        "wildcare_species_types": wildcare_species_types,
        "wildcare_species_sub_types": wildcare_species_sub_types,
        "age_choices": age_choices,
        "gender_choices": gender_choices,
        "baby_kangaroo_choices": baby_kangaroo_choices,
        "entangled_choices": entangled_choices,
        }
        res_json = json.dumps(res_json)
        return HttpResponse(res_json, content_type='application/json')


class ReferrerViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Referrer.objects.none()
    serializer_class = ReferrerSerializer

    def get_queryset(self):
        if is_compliance_management_user(self.request): 
            return Referrer.objects.all()
        return Referrer.objects.none()


class ReportTypeViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ReportType.objects.none()
    serializer_class = ReportTypeSerializer

    def get_queryset(self):
        if is_compliance_management_user(self.request):
            return ReportType.objects.all()
        return ReportType.objects.none()

    @action(detail=False, methods=['GET', ])
    @renderer_classes((JSONRenderer,))
    def get_distinct_queryset(self, request, *args, **kwargs):
        return_list = []
        if is_internal(self.request) or is_compliance_management_user(self.request):
            return_list = list(ReportType.objects.order_by('report_type','-version').distinct('report_type').values('id', 'report_type', 'version'))
        return Response(return_list)

    @action(detail=True, methods=['GET',])
    @renderer_classes((JSONRenderer,))
    def get_schema(self, request, *args, **kwargs):
        instance = self.get_object()
        try:
            serializer = ReportTypeSchemaSerializer(instance)
            return Response(
                serializer.data,
                status=status.HTTP_201_CREATED,
                )
                
        except serializers.ValidationError:
            print(traceback.print_exc())
            raise
        
        except Exception as e:
            print(traceback.print_exc())
            raise serializers.ValidationError("Internal System Error")
   

# TODO: check if the class below is used or not.  If no, remove.
class LocationViewSet(viewsets.GenericViewSet, mixins.CreateModelMixin, mixins.RetrieveModelMixin):
    queryset = Location.objects.none()
    serializer_class = LocationSerializer

    def get_queryset(self):
        if is_compliance_management_user(self.request): 
            return Location.objects.all()
        return Location.objects.none()

    @action(detail=False, methods=['GET', ])
    def optimised(self, request, *args, **kwargs):
        queryset = self.get_queryset().exclude(call_location__isnull=True)
        serializer = LocationSerializerOptimized(queryset, many=True)
        return Response(serializer.data)

    def create(self, request, *args, **kwargs):

        if not is_compliance_management_user(self.request):
            return Response(
                "user not authorised to create call email",
                status=status.HTTP_401_UNAUTHORIZED,
                )
        
        try:
            serializer = LocationSerializer(data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            if serializer.is_valid():
                serializer.save()
                headers = self.get_success_headers(serializer.data)
                return Response(
                    serializer.data,
                    status=status.HTTP_201_CREATED,
                    headers=headers
                    )
        except serializers.ValidationError:
            print(traceback.print_exc())
            raise
        except ValidationError as e:
            if hasattr(e, 'error_dict'):
                raise serializers.ValidationError(repr(e.error_dict))
            else:
                raise serializers.ValidationError(repr(e[0]))
        except Exception as e:
            print(traceback.print_exc())
            raise serializers.ValidationError("Internal System Error")


class EmailUserViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = EmailUser.objects.none()
    serializer_class = EmailUserSerializer
    filter_backends = (filters.SearchFilter,)
    search_fields = ('first_name', 'last_name', 
                     'legal_first_name', 
                     'legal_last_name', 
                     'email', 'phone_number', 'mobile_number', 'organisation')

    def get_queryset(self):
        exclude_staff = self.request.GET.get('exclude_staff')
        if is_compliance_management_user(self.request):
            if exclude_staff == 'true':
                return EmailUser.objects.filter(is_staff=False)
            else:
                return EmailUser.objects.all()
        return EmailUser.objects.none()


class MapLayerViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = MapLayer.objects.filter(availability__exact=True)
    serializer_class =  MapLayerSerializer

    def get_queryset(self):
        if is_compliance_management_user(self.request):
            return MapLayer.objects.filter(availability__exact=True)
        return MapLayer.objects.none()

