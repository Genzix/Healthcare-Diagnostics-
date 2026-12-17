from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import AllowAny, IsAuthenticated
from django.utils import timezone
import re

from django.db.models import Q

from .cities import city_key, filter_by_city, tidy_city
from .models import business_today

from .models import (
    DiagnosticPartner,
    PartnerServiceArea,
    PartnerSlot,
    PartnerTestPricing,
    PartnerPackagePricing,
)
from .serializers import (
    DiagnosticPartnerSerializer,
    DiagnosticPartnerDetailSerializer,
    PartnerServiceAreaSerializer,
    PartnerSlotSerializer,
    PartnerTestPricingSerializer,
    PartnerPackagePricingSerializer,
    PartnerProfileUpdateSerializer,
    CheckServiceabilitySerializer,
)
from diagnostics.views import IsCatalogueAdmin

from . import menu as partner_menu
from .menu import MenuError

ADMIN_CTX = {'include_internal': True}


class IsMenuAdmin(IsCatalogueAdmin):
    message = 'Only admins can manage partner menus and payouts.'


def _id_list(raw):
    """'1,2, 3' or ['1','2'] → [1, 2, 3]; junk is ignored."""
    if isinstance(raw, (list, tuple)):
        raw = ','.join(map(str, raw))
    return [int(x) for x in re.findall(r'\d+', raw or '')]


# =====================================================================
# Public Endpoints (Patients & Users)
# =====================================================================

class PartnerListView(APIView):
    """
    API endpoint: Browse all active diagnostic partner centres.
    Query parameters:
      - city: filter by city
      - pincode: filter centres in pincode
      - home_collection: 'true'/'false'
      - search: search centre name or address
    """
    permission_classes = [AllowAny]

    def get(self, request, *args, **kwargs):
        queryset = DiagnosticPartner.objects.filter(status='ACTIVE')

        # Trimmed, case / space-insensitive, alias-aware ("  bangalore " finds Bengaluru centres).
        city = tidy_city(request.query_params.get('city'))
        # Home collection: a lab that covers the patient's pincode qualifies even when it sits
        # in a neighbouring town (its city label differs), so it's OR-ed with the city match.
        service_pin = re.sub(r'\D', '', request.query_params.get('service_pincode') or '')[:6]
        if city and len(service_pin) == 6:
            in_city = filter_by_city(queryset, city).values('pk')
            queryset = queryset.filter(
                Q(pk__in=in_city) | Q(pincode=service_pin)
                | Q(service_areas__pincode=service_pin, service_areas__is_active=True)
            ).distinct()
        elif city:
            queryset = filter_by_city(queryset, city)

        pincode = (request.query_params.get('pincode') or '').strip()
        if pincode:
            queryset = queryset.filter(
                Q(pincode=pincode) | Q(service_areas__pincode=pincode, service_areas__is_active=True)
            ).distinct()

        home_collection = request.query_params.get('home_collection')
        if home_collection is not None:
            queryset = queryset.filter(offers_home_collection=home_collection.lower() in ['true', '1'])

        search = (request.query_params.get('search') or '').strip()
        if search:
            queryset = queryset.filter(
                Q(centre_name__icontains=search) |
                Q(address_line__icontains=search) |
                Q(city__icontains=search)
            )

        # Only centres that sell everything in the basket (respects CUSTOM menus and pauses).
        test_ids = _id_list(request.query_params.get('test_ids'))
        package_ids = _id_list(request.query_params.get('package_ids'))
        if test_ids or package_ids:
            queryset = partner_menu.partners_offering(queryset, test_ids, package_ids)

        serializer = DiagnosticPartnerSerializer(queryset, many=True)
        return Response(
            {
                "success": True,
                "count": len(serializer.data),
                "city": city or None,
                "partners": serializer.data,
            },
            status=status.HTTP_200_OK
        )

    def post(self, request, *args, **kwargs):
        view = AdminPartnerListCreateView()
        return view.post(request, *args, **kwargs)


class PartnerCityListView(APIView):
    """
    API endpoint: cities that currently have active diagnostic centres.

    GET /api/partners/cities/?home_collection=true
      → {"cities": [{"city": "Hyderabad", "centres": 3, "home_collection": 2}, ...]}

    Lets the booking flow suggest valid cities and say "no centres in X yet"
    before the patient reaches the schedule step. Spellings that differ only in
    case, spacing or a known alias are merged under the most common spelling.
    """
    permission_classes = [AllowAny]

    def get(self, request, *args, **kwargs):
        home_only = (request.query_params.get('home_collection') or '').lower() in ('true', '1')
        rows = DiagnosticPartner.objects.filter(status='ACTIVE').values_list('city', 'offers_home_collection')
        groups = {}
        for raw_city, home in rows:
            key = city_key(raw_city)
            if not key:
                continue
            g = groups.setdefault(key, {'names': {}, 'centres': 0, 'home_collection': 0})
            name = tidy_city(raw_city).title()
            g['names'][name] = g['names'].get(name, 0) + 1
            g['centres'] += 1
            g['home_collection'] += 1 if home else 0
        cities = [
            {
                'city': max(g['names'].items(), key=lambda kv: (kv[1], kv[0]))[0],
                'key': key,
                'centres': g['centres'],
                'home_collection': g['home_collection'],
            }
            for key, g in groups.items()
            if not home_only or g['home_collection']
        ]
        cities.sort(key=lambda c: (-c['centres'], c['city']))
        return Response({"success": True, "count": len(cities), "cities": cities}, status=status.HTTP_200_OK)


class PartnerDetailView(APIView):
    """
    API endpoint: View full diagnostic centre details, address, and home collection areas.
    """
    permission_classes = [AllowAny]

    def get(self, request, pk, *args, **kwargs):
        try:
            partner = DiagnosticPartner.objects.prefetch_related('service_areas').get(pk=pk, status='ACTIVE')
        except DiagnosticPartner.DoesNotExist:
            return Response(
                {"success": False, "message": "Diagnostic partner centre not found or not active."},
                status=status.HTTP_404_NOT_FOUND
            )

        serializer = DiagnosticPartnerDetailSerializer(partner)
        return Response(
            {
                "success": True,
                "partner": serializer.data,
            },
            status=status.HTTP_200_OK
        )


class PartnerSlotListView(APIView):
    """
    API endpoint: View available time slots for a partner centre.
    Query parameters:
      - date: YYYY-MM-DD (defaults to today)
      - service_mode: 'HOME_COLLECTION' or 'CENTRE_VISIT'
    """
    permission_classes = [AllowAny]

    def get(self, request, pk, *args, **kwargs):
        partner_id = pk
        date_str = request.query_params.get('date')
        import datetime as _dt
        try:
            target_date = _dt.date.fromisoformat(date_str) if date_str else business_today()
        except ValueError:
            return Response({"success": False, "message": "date must be YYYY-MM-DD."}, status=status.HTTP_400_BAD_REQUEST)
        if target_date < business_today():
            return Response({"success": True, "partner_id": partner_id, "date": str(target_date), "count": 0, "slots": []})

        queryset = PartnerSlot.objects.filter(
            partner_id=partner_id,
            date=target_date,
            is_active=True
        )

        service_mode = request.query_params.get('service_mode')
        if service_mode:
            queryset = queryset.filter(Q(service_mode=service_mode) | Q(service_mode='ALL'))

        # Only slots with free seats that haven't started (today's earlier slots drop off as the day goes on).
        available_slots = [slot for slot in queryset if slot.is_available]
        serializer = PartnerSlotSerializer(available_slots, many=True)

        return Response(
            {
                "success": True,
                "partner_id": partner_id,
                "date": str(target_date),
                "count": len(available_slots),
                "slots": serializer.data,
            },
            status=status.HTTP_200_OK
        )


class CheckServiceabilityView(APIView):
    """
    API endpoint: Check if a partner centre services a given pincode for home sample collection.
    Supports both POST and GET with query parameters ?pincode=...&partner_id=...
    """
    permission_classes = [AllowAny]

    def get(self, request, *args, **kwargs):
        pincode = request.query_params.get('pincode', '').strip()
        partner_id = request.query_params.get('partner_id')

        if not pincode:
            return Response(
                {"success": False, "message": "Pincode parameter is required."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if partner_id:
            try:
                partner = DiagnosticPartner.objects.get(pk=partner_id, status='ACTIVE')
            except DiagnosticPartner.DoesNotExist:
                return Response(
                    {"success": False, "message": "Diagnostic partner centre not found."},
                    status=status.HTTP_404_NOT_FOUND
                )
            is_serviceable = partner.is_serviceable(pincode)
            return Response({
                "success": True,
                "partner_id": partner.id,
                "centre_name": partner.centre_name,
                "pincode": pincode,
                "is_serviceable": is_serviceable,
                "home_collection_fee": float(partner.home_collection_fee),
                "message": "Home collection is available in this area." if is_serviceable else "Home collection is currently not available for this pincode.",
            }, status=status.HTTP_200_OK)

        # If no specific partner_id is provided, search all active partners
        serviceable_partners = DiagnosticPartner.objects.filter(
            status='ACTIVE',
            offers_home_collection=True,
            service_areas__pincode=pincode,
            service_areas__is_active=True
        ).distinct()

        is_serviceable = serviceable_partners.exists()
        return Response({
            "success": True,
            "pincode": pincode,
            "is_serviceable": is_serviceable,
            "serviceable_partners_count": serviceable_partners.count(),
            "partners": [
                {
                    "id": p.id,
                    "centre_name": p.centre_name,
                    "city": p.city,
                    "home_collection_fee": float(p.home_collection_fee)
                } for p in serviceable_partners
            ],
            "message": "Home collection is available in this area." if is_serviceable else "Home collection is currently not available for this pincode."
        }, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        serializer = CheckServiceabilitySerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {"success": False, "errors": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST
            )

        partner_id = serializer.validated_data['partner_id']
        pincode = serializer.validated_data['pincode']

        try:
            partner = DiagnosticPartner.objects.get(pk=partner_id, status='ACTIVE')
        except DiagnosticPartner.DoesNotExist:
            return Response(
                {"success": False, "message": "Diagnostic partner centre not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        is_serviceable = partner.is_serviceable(pincode)
        return Response(
            {
                "success": True,
                "partner_id": partner.id,
                "centre_name": partner.centre_name,
                "pincode": pincode,
                "is_serviceable": is_serviceable,
                "home_collection_fee": float(partner.home_collection_fee),
                "message": "Home collection is available in this area." if is_serviceable else "Home collection is currently not available for this pincode.",
            },
            status=status.HTTP_200_OK
        )


# =====================================================================
# Diagnostic Partner Dashboard Endpoints
# =====================================================================

def get_partner_for_user(user):
    if not user:
        return None
    try:
        if hasattr(user, 'partner_profile') and user.partner_profile:
            return user.partner_profile
    except Exception:
        pass
    return DiagnosticPartner.objects.filter(user=user).first()


class PartnerLoginView(APIView):
    """
    POST /api/partner/login/
    Dedicated Partner Login endpoint using email or phone number + password.
    Authenticates staff and lab managers of Diagnostic Partner centres.
    Allows partner centres created by Admin to log in without prior manual registration.
    Supports phone_number, mobile_number, mobile, username, or email.
    """
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):
        try:
            from accounts.services import normalize_phone_number, get_tokens_for_user
            from accounts.models import User
            from accounts.serializers import UserSerializer

            email = str(request.data.get('email') or '').strip()
            phone_number = str(
                request.data.get('phone_number') or 
                request.data.get('mobile_number') or 
                request.data.get('mobile') or 
                request.data.get('phone') or 
                request.data.get('username') or ''
            ).strip()
            password = str(request.data.get('password') or '')

            # If username was provided as an email address
            if not email and '@' in phone_number:
                email = phone_number
                phone_number = ''

            if not password:
                return Response({
                    "success": False,
                    "message": "Password is required for partner login."
                }, status=status.HTTP_400_BAD_REQUEST)

            if not email and not phone_number:
                return Response({
                    "success": False,
                    "message": "Partner email or mobile number is required."
                }, status=status.HTTP_400_BAD_REQUEST)

            user = None
            clean_phone = ""
            if email:
                user = User.objects.filter(email__iexact=email).first()

            if not user and phone_number:
                clean_phone = normalize_phone_number(phone_number)
                user = User.objects.filter(phone_number=clean_phone).first()
                if not user and not clean_phone.startswith('+'):
                    user = User.objects.filter(phone_number=f"+91{clean_phone}").first()
                if not user and clean_phone.startswith('+91'):
                    user = User.objects.filter(phone_number=clean_phone[3:]).first()

            # Partner centre resolution & auto-linking
            partner = None
            if user:
                partner = get_partner_for_user(user)

            if not partner:
                phone_variants = [p for p in [clean_phone, phone_number] if p]
                if clean_phone and not clean_phone.startswith('+'):
                    phone_variants.append(f"+91{clean_phone}")
                if clean_phone and clean_phone.startswith('+91'):
                    phone_variants.append(clean_phone[3:])

                partner_filter = Q(contact_phone__in=phone_variants)
                if email:
                    partner_filter = partner_filter | Q(contact_email__iexact=email)

                partner = DiagnosticPartner.objects.filter(partner_filter).first()

                if partner:
                    if partner.user:
                        user = partner.user
                    elif not user:
                        # Auto-provision user account for admin-onboarded partner
                        target_phone = clean_phone if clean_phone.startswith('+') else f"+91{clean_phone}" if clean_phone else None
                        existing_user = None
                        if target_phone:
                            existing_user = User.objects.filter(phone_number=target_phone).first()
                        if not existing_user and clean_phone:
                            existing_user = User.objects.filter(phone_number=clean_phone).first()
                        if not existing_user and partner.contact_email:
                            existing_user = User.objects.filter(email__iexact=partner.contact_email).first()

                        if existing_user:
                            user = existing_user
                        else:
                            user = User.objects.create_user(
                                phone_number=target_phone,
                                email=partner.contact_email or email or None,
                                password=password,
                                first_name=partner.contact_person or partner.centre_name,
                                role='LAB_STAFF',
                                is_phone_verified=True,
                            )
                        partner.user = user
                        partner.save(update_fields=['user'])
                    else:
                        # Partner exists, user exists: link them together!
                        partner.user = user
                        partner.save(update_fields=['user'])

            if not user or not user.check_password(password):
                return Response({
                    "success": False,
                    "message": "Invalid credentials. Please verify your email/phone and password."
                }, status=status.HTTP_401_UNAUTHORIZED)

            if not user.is_active:
                return Response({
                    "success": False,
                    "message": "This partner account has been deactivated."
                }, status=status.HTTP_403_FORBIDDEN)

            # Ensure partner profile is retrieved
            if not partner:
                partner = get_partner_for_user(user)

            if not partner and user.role != 'LAB_STAFF' and not user.is_staff:
                return Response({
                    "success": False,
                    "message": "No diagnostic partner centre profile associated with this account."
                }, status=status.HTTP_403_FORBIDDEN)

            if partner and partner.status == 'PENDING':
                return Response({
                    "success": False,
                    "message": "Your diagnostic partner centre is pending admin approval. You will receive access once verified."
                }, status=status.HTTP_403_FORBIDDEN)

            if partner and partner.status == 'SUSPENDED':
                return Response({
                    "success": False,
                    "message": "Your diagnostic partner centre is suspended. Please contact platform support."
                }, status=status.HTTP_403_FORBIDDEN)

            jwt_tokens = get_tokens_for_user(user)
            partner_data = None
            if partner:
                partner_data = DiagnosticPartnerDetailSerializer(partner).data

            response_data = {
                "success": True,
                "message": f"Welcome back, {partner.centre_name if partner else user.get_full_name() or user.phone_number}.",
                "partner": partner_data,
                "user": UserSerializer(user).data,
                "tokens": jwt_tokens
            }
            if jwt_tokens:
                response_data["token"] = jwt_tokens.get("access")
                response_data["access"] = jwt_tokens.get("access")
                response_data["refresh"] = jwt_tokens.get("refresh")

            return Response(response_data, status=status.HTTP_200_OK)
        except Exception as e:
            return Response({
                "success": False,
                "message": f"Login failed: {str(e)}"
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class PartnerRegistrationView(APIView):
    """
    POST /api/partner/register/
    Public Inbound Application endpoint:
    Allows diagnostic labs/scan centres to apply to become a partner on the platform.
    Creates a partner profile in 'PENDING' status awaiting admin verification & approval.
    """
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):
        from accounts.models import User
        from accounts.services import normalize_phone_number

        data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
        password = str(data.pop('password', '') or '').strip()
        service_pincodes = data.pop('service_pincodes', None)

        if not password:
            return Response({
                "success": False,
                "message": "Password is required to create your partner account."
            }, status=status.HTTP_400_BAD_REQUEST)

        # Force status to PENDING for public registrations
        data['status'] = 'PENDING'

        serializer = DiagnosticPartnerSerializer(data=data)
        if not serializer.is_valid():
            return Response({
                "success": False,
                "message": "Validation failed.",
                "errors": serializer.errors
            }, status=status.HTTP_400_BAD_REQUEST)

        contact_phone = serializer.validated_data.get('contact_phone', '')
        clean_phone = normalize_phone_number(contact_phone)
        if User.objects.filter(phone_number=clean_phone).exists():
            return Response({
                "success": False,
                "message": f"An account with phone number {contact_phone} already exists."
            }, status=status.HTTP_400_BAD_REQUEST)

        contact_email = serializer.validated_data.get('contact_email', '')
        if contact_email and User.objects.filter(email__iexact=contact_email).exists():
            return Response({
                "success": False,
                "message": f"An account with email {contact_email} already exists."
            }, status=status.HTTP_400_BAD_REQUEST)

        # Create user account for the partner
        target_phone = clean_phone if clean_phone.startswith('+') else f"+91{clean_phone}" if clean_phone else None
        user = User.objects.create_user(
            phone_number=target_phone,
            email=contact_email or '',
            password=password,
            first_name=serializer.validated_data.get('contact_person') or serializer.validated_data.get('centre_name'),
            role='LAB_STAFF',
            is_phone_verified=True,
        )

        partner = serializer.save(user=user)

        # If service pincodes provided, create them
        if service_pincodes and isinstance(service_pincodes, list):
            for pin in service_pincodes:
                p_code = str(pin).strip()
                if p_code:
                    PartnerServiceArea.objects.get_or_create(
                        partner=partner,
                        pincode=p_code,
                        defaults={'city': partner.city, 'is_active': True}
                    )

        from bookings.notifications import notify_admins
        notify_admins('PARTNER_SIGNUP', 'New partner awaiting approval',
                      f"{partner.centre_name}{f', {partner.city}' if partner.city else ''} applied to join as a diagnostic partner. "
                      "Review the documents and approve or reject.", ref=partner.centre_name, exclude=user)
        detail_serializer = DiagnosticPartnerDetailSerializer(partner)
        return Response({
            "success": True,
            "message": f"Diagnostic partner application for '{partner.centre_name}' submitted successfully. Your account is pending admin verification.",
            "partner": detail_serializer.data,
            "status": "PENDING"
        }, status=status.HTTP_201_CREATED)

        jwt_tokens = get_tokens_for_user(user)
        partner_data = None
        if partner:
            partner_data = {
                "id": partner.id,
                "centre_name": partner.centre_name,
                "license_number": partner.license_number,
                "city": partner.city,
                "status": partner.status,
                "offers_home_collection": partner.offers_home_collection,
            }

        return Response({
            "success": True,
            "message": f"Welcome back, {partner.centre_name if partner else user.get_full_name() or user.phone_number}.",
            "partner": partner_data,
            "user": UserSerializer(user).data,
            "tokens": jwt_tokens
        }, status=status.HTTP_200_OK)


class PartnerProfileManageView(APIView):
    """
    Partner Dashboard: View & manage partner centre profile.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        partner = get_partner_for_user(request.user)
        if not partner:
            return Response(
                {"success": False, "message": "No diagnostic partner profile associated with this account."},
                status=status.HTTP_403_FORBIDDEN
            )
        serializer = DiagnosticPartnerDetailSerializer(partner)
        return Response({"success": True, "partner": serializer.data}, status=status.HTTP_200_OK)

    def patch(self, request, *args, **kwargs):
        partner = get_partner_for_user(request.user)
        if not partner:
            return Response(
                {"success": False, "message": "No diagnostic partner profile associated with this account."},
                status=status.HTTP_403_FORBIDDEN
            )
        serializer = PartnerProfileUpdateSerializer(partner, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response({"success": False, "errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)
        serializer.save()
        return Response(
            {"success": True, "message": "Centre profile updated successfully.", "partner": serializer.data},
            status=status.HTTP_200_OK
        )


class PartnerServiceAreaListCreateView(APIView):
    """
    Partner Dashboard: Manage home collection service areas.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        partner = get_partner_for_user(request.user)
        if not partner:
            return Response({"success": False, "message": "Partner profile required."}, status=status.HTTP_403_FORBIDDEN)
        areas = partner.service_areas.all()
        serializer = PartnerServiceAreaSerializer(areas, many=True)
        return Response({"success": True, "service_areas": serializer.data}, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        partner = get_partner_for_user(request.user)
        if not partner:
            return Response({"success": False, "message": "Partner profile required."}, status=status.HTTP_403_FORBIDDEN)
        serializer = PartnerServiceAreaSerializer(data=request.data)
        if not serializer.is_valid():
            return Response({"success": False, "errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)
        area = serializer.save(partner=partner)
        return Response(
            {"success": True, "message": f"Service area for pincode {area.pincode} added.", "service_area": serializer.data},
            status=status.HTTP_201_CREATED
        )


class PartnerServiceAreaDeleteView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, pk, *args, **kwargs):
        partner = get_partner_for_user(request.user)
        if not partner:
            return Response({"success": False, "message": "Partner profile required."}, status=status.HTTP_403_FORBIDDEN)
        try:
            area = partner.service_areas.get(pk=pk)
            area.delete()
            return Response({"success": True, "message": "Service area removed."}, status=status.HTTP_200_OK)
        except PartnerServiceArea.DoesNotExist:
            return Response({"success": False, "message": "Service area not found."}, status=status.HTTP_404_NOT_FOUND)


def _parse_iso_date(value):
    from datetime import date as _date
    try:
        return _date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _first_error(errors):
    """Flatten a DRF error dict/list into one human readable message."""
    if isinstance(errors, dict):
        for key, val in errors.items():
            msg = _first_error(val)
            if msg:
                return msg if key in ('non_field_errors', 'detail') else f"{key}: {msg}"
    elif isinstance(errors, (list, tuple)):
        for val in errors:
            msg = _first_error(val)
            if msg:
                return msg
    elif errors:
        return str(errors)
    return ''


class PartnerSlotListCreateView(APIView):
    """
    Partner Dashboard: configure available dates and time slots.

    GET  /api/partner/slots/
         ?date=YYYY-MM-DD                         single day (default: today)
         ?start_date=YYYY-MM-DD&end_date=...      inclusive range (max 92 days)
         &service_mode=HOME_COLLECTION|CENTRE_VISIT|ALL
         &include_inactive=false                  hide deactivated slots
    POST /api/partner/slots/
         single:  {date, start_time, end_time, service_mode, max_capacity}
         bulk:    {"slots": [ {...}, ... ], "on_conflict": "skip" | "fail"}
                  skip (default) -> creates every valid slot, reports the rest
                  fail           -> all-or-nothing, rolls back on the first error
    """
    permission_classes = [IsAuthenticated]
    MAX_RANGE_DAYS = 92
    MAX_BULK = 500

    def get(self, request, *args, **kwargs):
        from datetime import timedelta
        from django.db.models import Sum, Count

        partner = get_partner_for_user(request.user)
        if not partner:
            return Response({"success": False, "message": "Partner profile required."}, status=status.HTTP_403_FORBIDDEN)

        params = request.query_params
        if params.get('start_date') or params.get('end_date'):
            start = _parse_iso_date(params.get('start_date')) or timezone.localdate()
            end = _parse_iso_date(params.get('end_date')) or start
            if end < start:
                return Response({"success": False, "message": "end_date must be on or after start_date."}, status=status.HTTP_400_BAD_REQUEST)
            if (end - start).days > self.MAX_RANGE_DAYS:
                end = start + timedelta(days=self.MAX_RANGE_DAYS)
        else:
            start = _parse_iso_date(params.get('date')) or timezone.localdate()
            end = start

        slots = partner.slots.filter(date__range=(start, end))
        mode = (params.get('service_mode') or '').upper()
        if mode in ('HOME_COLLECTION', 'CENTRE_VISIT'):
            slots = slots.filter(service_mode__in=[mode, 'ALL'])
        elif mode == 'ALL':
            slots = slots.filter(service_mode='ALL')
        if str(params.get('include_inactive', 'true')).lower() in ('0', 'false', 'no'):
            slots = slots.filter(is_active=True)
        slots = slots.order_by('date', 'start_time')

        totals = slots.filter(is_active=True).aggregate(
            capacity=Sum('max_capacity'), booked=Sum('booked_count'), count=Count('id')
        )
        return Response({
            "success": True,
            "range": {"start_date": start.isoformat(), "end_date": end.isoformat()},
            "summary": {
                "total_slots": slots.count(),
                "active_slots": totals['count'] or 0,
                "total_capacity": totals['capacity'] or 0,
                "booked": totals['booked'] or 0,
            },
            "slots": PartnerSlotSerializer(slots, many=True).data,
        }, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        partner = get_partner_for_user(request.user)
        if not partner:
            return Response({"success": False, "message": "Partner profile required."}, status=status.HTTP_403_FORBIDDEN)

        data = request.data
        if isinstance(data, list) or (hasattr(data, 'get') and isinstance(data.get('slots'), list)):
            items = data if isinstance(data, list) else data.get('slots')
            on_conflict = 'skip' if isinstance(data, list) else str(data.get('on_conflict', 'skip')).lower()
            return self._bulk_create(partner, items, on_conflict)

        serializer = PartnerSlotSerializer(data=data, context={'partner': partner, 'request': request})
        if not serializer.is_valid():
            return Response({"success": False, "message": _first_error(serializer.errors), "errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)
        slot = serializer.save(partner=partner)
        return Response({"success": True, "message": "Slot created successfully.", "slot": PartnerSlotSerializer(slot).data}, status=status.HTTP_201_CREATED)

    def _bulk_create(self, partner, items, on_conflict):
        from django.db import transaction

        if not items:
            return Response({"success": False, "message": "No slots supplied."}, status=status.HTTP_400_BAD_REQUEST)
        if len(items) > self.MAX_BULK:
            return Response({"success": False, "message": f"At most {self.MAX_BULK} slots can be created at once."}, status=status.HTTP_400_BAD_REQUEST)

        created, skipped = [], []
        with transaction.atomic():
            # Serialize concurrent bulk runs for the same partner so overlap checks stay sound.
            DiagnosticPartner.objects.select_for_update().filter(pk=partner.pk).first()
            for index, item in enumerate(items):
                # Each item is validated against the DB *after* the previous ones were saved,
                # so overlaps inside the same batch are caught too.
                serializer = PartnerSlotSerializer(data=item, context={'partner': partner})
                if serializer.is_valid():
                    created.append(serializer.save(partner=partner))
                    continue
                reason = _first_error(serializer.errors)
                if on_conflict == 'fail':
                    transaction.set_rollback(True)
                    return Response({
                        "success": False,
                        "message": f"Slot #{index + 1} ({item.get('date')} {item.get('start_time')}): {reason}",
                        "errors": {"index": index, "detail": serializer.errors},
                    }, status=status.HTTP_400_BAD_REQUEST)
                skipped.append({
                    "index": index,
                    "date": item.get('date'),
                    "start_time": item.get('start_time'),
                    "end_time": item.get('end_time'),
                    "reason": reason,
                })

        return Response({
            "success": True,
            "message": f"Created {len(created)} slot(s)" + (f", skipped {len(skipped)}." if skipped else "."),
            "created_count": len(created),
            "skipped_count": len(skipped),
            "slots": PartnerSlotSerializer(created, many=True).data,
            "skipped": skipped,
        }, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class PartnerSlotDetailView(APIView):
    """
    GET    /api/partner/slots/<pk>/
    PATCH  /api/partner/slots/<pk>/   {max_capacity?, is_active?, start_time?, end_time?, date?, service_mode?}
    DELETE /api/partner/slots/<pk>/   only when nothing is booked; otherwise deactivate it
    """
    permission_classes = [IsAuthenticated]

    def _get(self, request, pk):
        partner = get_partner_for_user(request.user)
        if not partner:
            return None, Response({"success": False, "message": "Partner profile required."}, status=status.HTTP_403_FORBIDDEN)
        slot = partner.slots.filter(pk=pk).first()
        if not slot:
            return None, Response({"success": False, "message": "Slot not found."}, status=status.HTTP_404_NOT_FOUND)
        return slot, None

    def get(self, request, pk, *args, **kwargs):
        slot, err = self._get(request, pk)
        if err:
            return err
        return Response({"success": True, "slot": PartnerSlotSerializer(slot).data})

    def patch(self, request, pk, *args, **kwargs):
        from django.db import transaction

        with transaction.atomic():
            slot, err = self._get(request, pk)
            if err:
                return err
            slot = PartnerSlot.objects.select_for_update().get(pk=slot.pk)
            serializer = PartnerSlotSerializer(slot, data=request.data, partial=True, context={'partner': slot.partner})
            if not serializer.is_valid():
                return Response({"success": False, "message": _first_error(serializer.errors), "errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)
            slot = serializer.save()
        return Response({"success": True, "message": "Slot updated.", "slot": PartnerSlotSerializer(slot).data})

    def delete(self, request, pk, *args, **kwargs):
        slot, err = self._get(request, pk)
        if err:
            return err
        if slot.booked_count > 0:
            return Response({
                "success": False,
                "message": f"This slot has {slot.booked_count} booking(s). Deactivate it instead of deleting.",
            }, status=status.HTTP_409_CONFLICT)
        slot.delete()
        return Response({"success": True, "message": "Slot deleted."}, status=status.HTTP_200_OK)


class _PartnerMenuPortalView(APIView):
    """
    Partner Dashboard: the centre's menu with patient prices and what the centre earns.

    GET   → {items: [{id, code, name, mrp, price, you_earn, paused, live}], totals}
    POST  {id | test_id | package_id, paused: bool}  → pause / resume one item.

    Prices are set by the 1MinDoc admin per partner; partners can only pause
    items they temporarily can't run (e.g. reagent out of stock).
    """
    permission_classes = [IsAuthenticated]
    kind = 'test'

    def get(self, request, *args, **kwargs):
        partner = get_partner_for_user(request.user)
        if not partner:
            return Response({"success": False, "message": "Partner profile required."}, status=status.HTTP_403_FORBIDDEN)
        offers = partner_menu.menu_items(partner, self.kind, only_menu=True)
        rows = [partner_menu.partner_row(o) for o in offers
                if o.offered or (o.row is not None and o.row.partner_paused and o.row.is_available)]
        live = [r for r in rows if r['live']]
        return Response({
            "success": True,
            "partner": {"id": partner.id, "code": partner.code, "menu_mode": partner.menu_mode},
            "count": len(rows),
            "live_count": len(live),
            "paused_count": sum(1 for r in rows if r['paused']),
            "items": rows,
            # legacy key read by older portal builds
            f"{self.kind}_pricings": rows,
        }, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        partner = get_partner_for_user(request.user)
        if not partner:
            return Response({"success": False, "message": "Partner profile required."}, status=status.HTTP_403_FORBIDDEN)
        data = request.data
        item_id = data.get('id') or data.get(f'{self.kind}_id')
        if 'price' in data and 'paused' not in data and 'is_available' not in data:
            return Response({
                "success": False,
                "message": "Prices are set by 1MinDoc for your centre. Contact support to change them.",
            }, status=status.HTTP_403_FORBIDDEN)
        if 'paused' in data:
            paused = str(data.get('paused')).lower() in ('true', '1', 'yes')
        else:
            paused = str(data.get('is_available', True)).lower() not in ('true', '1', 'yes')
        try:
            offer = partner_menu.set_paused(partner, self.kind, item_id, paused)
        except MenuError as e:
            return Response({"success": False, "message": e.message}, status=e.status)
        row = partner_menu.partner_row(offer)
        return Response({
            "success": True,
            "message": f"{row['name']} {'paused' if paused else 'is live again'}.",
            "item": row,
            "pricing": row,
        }, status=status.HTTP_200_OK)


class PartnerTestPricingManageView(_PartnerMenuPortalView):
    kind = 'test'


class PartnerPackagePricingManageView(_PartnerMenuPortalView):
    kind = 'package'


class PartnerDashboardSummaryView(APIView):
    """
    Partner Dashboard: View high-level metrics (incoming, confirmed, completed bookings, etc.).
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        partner = get_partner_for_user(request.user)
        if not partner:
            return Response({"success": False, "message": "Partner profile required."}, status=status.HTTP_403_FORBIDDEN)

        from django.db.models import Count, Sum
        from django.utils import timezone
        from bookings import workflow as wf

        bookings = partner.bookings.all()
        by_status = dict(bookings.values('booking_status').annotate(n=Count('id')).values_list('booking_status', 'n'))

        def count_of(statuses):
            return sum(by_status.get(s, 0) for s in statuses)

        incoming = by_status.get(wf.AWAITING_PARTNER_CONFIRMATION, 0)
        confirmed = by_status.get(wf.CONFIRMED, 0)
        in_lab = count_of(wf.IN_LAB)
        awaiting_verification = by_status.get(wf.REPORT_UPLOADED, 0)
        awaiting_release = by_status.get(wf.REPORT_VERIFIED, 0)
        completed = count_of(wf.COMPLETED)
        live = bookings.exclude(booking_status__in=wf.VOID)
        money = live.aggregate(adv=Sum('advance_amount_paid'), due=Sum('balance_amount_due'), paid=Sum('balance_amount_paid'),
                               earned=Sum('partner_payout_amount', filter=Q(booking_status__in=wf.COMPLETED)),
                               pipeline=Sum('partner_payout_amount'))
        outstanding = max((money['due'] or 0) - (money['paid'] or 0), 0)
        today = bookings.filter(booking_date=timezone.localdate()).exclude(booking_status__in=wf.VOID).count()

        return Response(
            {
                "success": True,
                "partner": {
                    "id": partner.id,
                    "centre_name": partner.centre_name,
                    "status": partner.status,
                },
                "partner_name": partner.centre_name,
                "metrics": {
                    # legacy keys
                    "incoming_requests_awaiting_confirmation": incoming,
                    "confirmed_upcoming_bookings": confirmed,
                    "samples_collected_in_progress": in_lab,
                    "tests_completed": completed,
                    "total_bookings": bookings.count(),
                    # keys read by the partner portal
                    "pending_confirmation_count": incoming,
                    "confirmed_count": confirmed,
                    "sample_collection_count": in_lab,
                    "completed_count": completed,
                    "awaiting_verification_count": awaiting_verification,
                    "awaiting_release_count": awaiting_release,
                    "total_advance_collected": float(money['adv'] or 0),
                    "outstanding_balance": float(outstanding),
                    "today_count": today,
                    "earnings_completed": float(money['earned'] or 0),
                    "earnings_pipeline": float(money['pipeline'] or 0),
                    "status_breakdown": {s: by_status.get(s, 0) for s in wf.PIPELINE},
                }
            },
            status=status.HTTP_200_OK
        )


# =====================================================================
# Admin Diagnostic Partner Management Endpoints
# =====================================================================

class AdminPartnerListCreateView(APIView):
    """
    GET  /api/admin/partners/  - List all diagnostic partners (active, pending, suspended)
    POST /api/admin/partners/  - Create/onboard a new diagnostic partner centre
    """
    permission_classes = [AllowAny]

    def get(self, request, *args, **kwargs):
        queryset = DiagnosticPartner.objects.all().order_by('-created_at')

        status_filter = request.query_params.get('status')
        if status_filter:
            queryset = queryset.filter(status__iexact=status_filter)

        city = request.query_params.get('city')
        if city:
            queryset = queryset.filter(city__iexact=city)

        search = request.query_params.get('search')
        if search:
            queryset = queryset.filter(
                Q(centre_name__icontains=search) |
                Q(license_number__icontains=search) |
                Q(contact_person__icontains=search) |
                Q(city__icontains=search)
            )

        serializer = DiagnosticPartnerDetailSerializer(queryset, many=True, context=ADMIN_CTX)
        return Response({
            "success": True,
            "count": queryset.count(),
            "partners": serializer.data,
            "results": serializer.data,
        }, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
        service_pincodes = data.pop('service_pincodes', None)
        user_id = data.get('user_id') or data.get('user')
        password = data.pop('password', None)

        serializer = DiagnosticPartnerSerializer(data=data, context=ADMIN_CTX)
        if not serializer.is_valid():
            return Response({
                "success": False,
                "message": "Failed to onboard diagnostic partner.",
                "errors": serializer.errors,
            }, status=status.HTTP_400_BAD_REQUEST)

        partner = serializer.save()

        # Link existing or auto-create User account for partner dashboard login
        from django.contrib.auth import get_user_model
        from accounts.services import normalize_phone_number
        User = get_user_model()

        clean_phone = normalize_phone_number(partner.contact_phone)
        partner_user = None

        if user_id:
            partner_user = User.objects.filter(pk=user_id).first()
        elif clean_phone:
            partner_user = User.objects.filter(phone_number=clean_phone).first()
            if not partner_user and not clean_phone.startswith('+'):
                partner_user = User.objects.filter(phone_number=f"+91{clean_phone}").first()
        elif partner.contact_email:
            partner_user = User.objects.filter(email__iexact=partner.contact_email).first()

        # If user account doesn't exist, auto-create it with role LAB_STAFF
        if not partner_user and (clean_phone or partner.contact_email):
            target_phone = clean_phone if clean_phone.startswith('+') else f"+91{clean_phone}" if clean_phone else None
            partner_user = User.objects.create_user(
                phone_number=target_phone,
                email=partner.contact_email or '',
                password=password or 'Partner@123',
                first_name=partner.contact_person or partner.centre_name,
                role='LAB_STAFF',
                is_phone_verified=True,
            )
        elif partner_user and password:
            partner_user.set_password(password)
            partner_user.role = 'LAB_STAFF'
            partner_user.save()

        if partner_user and not partner.user:
            partner.user = partner_user
            partner.save(update_fields=['user'])

        # If initial service pincodes provided, create them
        if service_pincodes and isinstance(service_pincodes, list):
            for pin in service_pincodes:
                p_code = str(pin).strip()
                if p_code:
                    PartnerServiceArea.objects.get_or_create(
                        partner=partner,
                        pincode=p_code,
                        defaults={'city': partner.city, 'is_active': True}
                    )

        detail_serializer = DiagnosticPartnerDetailSerializer(partner, context=ADMIN_CTX)
        return Response({
            "success": True,
            "message": f"Diagnostic partner '{partner.centre_name}' onboarded successfully.",
            "partner": detail_serializer.data,
            "results": detail_serializer.data,
        }, status=status.HTTP_201_CREATED)


class AdminPartnerDetailView(APIView):
    """
    GET    /api/admin/partners/<id>/ - Retrieve full partner details
    PATCH  /api/admin/partners/<id>/ - Update partner details
    PUT    /api/admin/partners/<id>/ - Update partner details
    DELETE /api/admin/partners/<id>/ - Remove partner centre
    """
    permission_classes = [AllowAny]

    def get_object(self, pk):
        try:
            return DiagnosticPartner.objects.prefetch_related('service_areas').get(pk=pk)
        except DiagnosticPartner.DoesNotExist:
            return None

    def get(self, request, pk, *args, **kwargs):
        partner = self.get_object(pk)
        if not partner:
            return Response({"success": False, "message": "Diagnostic partner not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response({"success": True, "partner": DiagnosticPartnerDetailSerializer(partner, context=ADMIN_CTX).data}, status=status.HTTP_200_OK)

    def patch(self, request, pk, *args, **kwargs):
        partner = self.get_object(pk)
        if not partner:
            return Response({"success": False, "message": "Diagnostic partner not found."}, status=status.HTTP_404_NOT_FOUND)
        serializer = DiagnosticPartnerSerializer(partner, data=request.data, partial=True, context=ADMIN_CTX)
        if not serializer.is_valid():
            return Response({"success": False, "errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)
        updated = serializer.save()
        return Response({
            "success": True,
            "message": f"Partner '{updated.centre_name}' updated successfully.",
            "partner": DiagnosticPartnerDetailSerializer(updated, context=ADMIN_CTX).data,
        }, status=status.HTTP_200_OK)

    def put(self, request, pk, *args, **kwargs):
        return self.patch(request, pk, *args, **kwargs)

    def delete(self, request, pk, *args, **kwargs):
        partner = self.get_object(pk)
        if not partner:
            return Response({"success": False, "message": "Diagnostic partner not found."}, status=status.HTTP_404_NOT_FOUND)
        partner_name = partner.centre_name
        partner.delete()
        return Response({
            "success": True,
            "message": f"Partner '{partner_name}' deleted successfully."
        }, status=status.HTTP_200_OK)




# =====================================================================
# Admin: per-partner menu (tests & packages, codes, three prices)
# =====================================================================

class AdminPartnerMenuView(APIView):
    """
    GET  /api/admin/partners/<id>/menu/?kind=test|package
         → every catalogue item resolved for this partner: on_menu, code, mrp / price /
           partner_price (effective + override + catalogue default), margin, warnings,
           plus a summary of both kinds.

    POST /api/admin/partners/<id>/menu/   (JSON)
         {"action": "add",    "kind": "test", "ids": [..]}            put on the menu
         {"action": "remove", "kind": "test", "ids": [..]}            take off (prices kept)
         {"action": "reset",  "kind": "test", "ids": [..]}            forget overrides & code
         {"action": "update", "kind": "test", "items": [{id, mrp?, price?, partner_price?, code?, on_menu?}],
                              "dry_run": false}                         null = follow catalogue
         {"action": "rule",   "kind": "test", "ids": [..], "rule": {...}, "dry_run": true}
         {"action": "settings", "menu_mode": "CUSTOM", "payout_percent": 70, "code": "1MD-HYD"}
    """
    permission_classes = [IsMenuAdmin]

    def _partner(self, pk):
        return DiagnosticPartner.objects.filter(pk=pk).first()

    def _payload(self, partner, kind):
        offers = partner_menu.menu_items(partner, kind)
        return {
            "success": True,
            "partner": {
                "id": partner.id,
                "centre_name": partner.centre_name,
                "code": partner.code,
                "menu_mode": partner.menu_mode,
                "payout_percent": float(partner.payout_percent) if partner.payout_percent is not None else None,
            },
            "kind": kind,
            "summary": partner_menu.menu_summary(partner),
            "items": [partner_menu.admin_row(o) for o in offers],
        }

    def get(self, request, pk, *args, **kwargs):
        partner = self._partner(pk)
        if not partner:
            return Response({"success": False, "message": "Diagnostic partner not found."}, status=status.HTTP_404_NOT_FOUND)
        kind = request.query_params.get('kind', 'test')
        if kind not in partner_menu.KINDS:
            return Response({"success": False, "message": "kind must be test or package."}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self._payload(partner, kind), status=status.HTTP_200_OK)

    def post(self, request, pk, *args, **kwargs):
        partner = self._partner(pk)
        if not partner:
            return Response({"success": False, "message": "Diagnostic partner not found."}, status=status.HTTP_404_NOT_FOUND)
        data = request.data if isinstance(request.data, dict) else {}
        action = data.get('action')
        kind = data.get('kind', 'test')
        if kind not in partner_menu.KINDS:
            return Response({"success": False, "message": "kind must be test or package."}, status=status.HTTP_400_BAD_REQUEST)
        dry_run = str(data.get('dry_run', False)).lower() in ('true', '1')
        try:
            if action == 'add':
                result = partner_menu.set_on_menu(partner, kind, data.get('ids'), on=True)
            elif action == 'remove':
                result = partner_menu.set_on_menu(partner, kind, data.get('ids'), on=False)
            elif action == 'reset':
                result = partner_menu.reset(partner, kind, data.get('ids'))
            elif action == 'update':
                result = partner_menu.update(partner, kind, data.get('items'), dry_run=dry_run)
            elif action == 'rule':
                result = partner_menu.apply_rule(partner, kind, data.get('ids'), data.get('rule'), dry_run=dry_run)
            elif action == 'settings':
                fields = {k: data[k] for k in ('menu_mode', 'payout_percent', 'code') if k in data}
                ser = DiagnosticPartnerSerializer(partner, data=fields, partial=True, context=ADMIN_CTX)
                if not ser.is_valid():
                    return Response({"success": False, "message": _first_error(ser.errors), "errors": ser.errors},
                                    status=status.HTTP_400_BAD_REQUEST)
                if 'menu_mode' in fields and fields['menu_mode'] not in (DiagnosticPartner.MENU_FULL, DiagnosticPartner.MENU_CUSTOM):
                    return Response({"success": False, "message": "menu_mode must be FULL or CUSTOM."}, status=status.HTTP_400_BAD_REQUEST)
                partner = ser.save()
                result = {"settings": "saved"}
            else:
                return Response({"success": False, "message": "Unknown action."}, status=status.HTTP_400_BAD_REQUEST)
        except MenuError as e:
            return Response({"success": False, "message": e.message, "errors": e.errors}, status=e.status)

        if dry_run:
            return Response({"success": True, "result": result}, status=status.HTTP_200_OK)
        partner.refresh_from_db()
        return Response({"success": True, "result": result, **self._payload(partner, kind)}, status=status.HTTP_200_OK)
