from django.db.models import Q
from django.http import HttpResponse
from rest_framework import status
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny, BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from . import importer
from .models import Category, DiagnosticTest, HealthPackage
from .sample_types import parse_sample_types
from .serializers import (
    CategorySerializer,
    DiagnosticTestSerializer,
    HealthPackageSerializer,
)


class IsCatalogueAdmin(BasePermission):
    """Staff, superusers and users with role ADMIN (same rule as /api/admin/me/)."""
    message = 'Only admins can import tests.'

    def has_permission(self, request, view):
        u = request.user
        return bool(u and u.is_authenticated and (u.is_staff or u.is_superuser or getattr(u, 'role', '') == 'ADMIN'))


def _is_admin_path(request):
    return request.path.startswith('/api/admin/')


def _ctx(request):
    return {'include_internal': _is_admin_path(request)}


def _flag(value, default):
    if value in (None, ''):
        return default
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


class CategoryListView(APIView):
    """
    API endpoint: Browse and create diagnostic test categories.
    """
    permission_classes = [AllowAny]

    def get(self, request, *args, **kwargs):
        categories = Category.objects.filter(is_active=True)
        serializer = CategorySerializer(categories, many=True)
        return Response(
            {
                "success": True,
                "count": categories.count(),
                "categories": serializer.data,
            },
            status=status.HTTP_200_OK
        )

    def post(self, request, *args, **kwargs):
        serializer = CategorySerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {"success": False, "errors": serializer.errors, "message": "Failed to create category."},
                status=status.HTTP_400_BAD_REQUEST
            )
        category = serializer.save()
        return Response(
            {
                "success": True,
                "message": f"Category '{category.name}' created successfully.",
                "category": CategorySerializer(category).data,
            },
            status=status.HTTP_201_CREATED
        )


class DiagnosticTestListView(APIView):
    """
    API endpoint: Browse, search, and create diagnostic tests.
    Query parameters for GET:
      - search: keyword search on name or code
      - category: filter by category ID or slug
      - sample_type: filter by sample type (BLOOD, URINE, etc.)
      - fasting: filter by fasting required (true/false)
    """
    permission_classes = [AllowAny]

    def get(self, request, *args, **kwargs):
        is_admin_endpoint = request.path.startswith('/api/admin/')
        if is_admin_endpoint or request.query_params.get('include_all') in ['true', '1']:
            queryset = DiagnosticTest.objects.all().select_related('category')
            is_avail = request.query_params.get('is_available')
            if is_avail is not None:
                queryset = queryset.filter(is_available=is_avail.lower() in ['true', '1'])
        else:
            queryset = DiagnosticTest.objects.filter(is_available=True).select_related('category')

        search = request.query_params.get('search')
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) |
                Q(code__icontains=search) |
                Q(description__icontains=search)
            )

        category = request.query_params.get('category')
        if category:
            if category.isdigit():
                queryset = queryset.filter(category_id=category)
            else:
                queryset = queryset.filter(category__slug=category)

        # ?sample_type=BLOOD or ?sample_type=BLOOD,CSF -> tests accepting any of them
        sample_type = request.query_params.get('sample_type') or request.query_params.get('sample_types')
        if sample_type:
            codes, _ = parse_sample_types(sample_type)
            match = Q()
            for code in codes:
                match |= Q(sample_type=code) | Q(sample_types__icontains=f'"{code}"')
            queryset = queryset.filter(match) if codes else queryset.none()

        fasting = request.query_params.get('fasting')
        if fasting is not None:
            queryset = queryset.filter(fasting_required=fasting.lower() in ['true', '1'])

        serializer = DiagnosticTestSerializer(queryset, many=True, context={'include_internal': is_admin_endpoint})
        return Response(
            {
                "success": True,
                "count": queryset.count(),
                "tests": serializer.data,
                "results": serializer.data,
            },
            status=status.HTTP_200_OK
        )

    def post(self, request, *args, **kwargs):
        serializer = DiagnosticTestSerializer(data=request.data, context=_ctx(request))
        if not serializer.is_valid():
            return Response(
                {"success": False, "errors": serializer.errors, "message": "Failed to create diagnostic test."},
                status=status.HTTP_400_BAD_REQUEST
            )
        test = serializer.save()
        return Response(
            {
                "success": True,
                "message": f"Diagnostic test '{test.name}' created successfully.",
                "test": DiagnosticTestSerializer(test, context=_ctx(request)).data,
            },
            status=status.HTTP_201_CREATED
        )


class DiagnosticTestDetailView(APIView):
    """
    API endpoint: Retrieve, update, or remove individual diagnostic tests.
    """
    permission_classes = [AllowAny]

    def get(self, request, pk, *args, **kwargs):
        try:
            test = DiagnosticTest.objects.select_related('category').get(pk=pk)
        except DiagnosticTest.DoesNotExist:
            return Response(
                {"success": False, "message": "Diagnostic test not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        serializer = DiagnosticTestSerializer(test, context=_ctx(request))
        return Response(
            {
                "success": True,
                "test": serializer.data,
            },
            status=status.HTTP_200_OK
        )

    def put(self, request, pk, *args, **kwargs):
        try:
            test = DiagnosticTest.objects.get(pk=pk)
        except DiagnosticTest.DoesNotExist:
            return Response(
                {"success": False, "message": "Diagnostic test not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        serializer = DiagnosticTestSerializer(test, data=request.data, context=_ctx(request))
        if not serializer.is_valid():
            return Response(
                {"success": False, "errors": serializer.errors, "message": "Failed to update test."},
                status=status.HTTP_400_BAD_REQUEST
            )
        updated_test = serializer.save()
        return Response(
            {
                "success": True,
                "message": f"Diagnostic test '{updated_test.name}' updated successfully.",
                "test": DiagnosticTestSerializer(updated_test, context=_ctx(request)).data,
            },
            status=status.HTTP_200_OK
        )

    def patch(self, request, pk, *args, **kwargs):
        try:
            test = DiagnosticTest.objects.get(pk=pk)
        except DiagnosticTest.DoesNotExist:
            return Response(
                {"success": False, "message": "Diagnostic test not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        serializer = DiagnosticTestSerializer(test, data=request.data, partial=True, context=_ctx(request))
        if not serializer.is_valid():
            return Response(
                {"success": False, "errors": serializer.errors, "message": "Failed to update test."},
                status=status.HTTP_400_BAD_REQUEST
            )
        updated_test = serializer.save()
        return Response(
            {
                "success": True,
                "message": f"Diagnostic test '{updated_test.name}' updated successfully.",
                "test": DiagnosticTestSerializer(updated_test, context=_ctx(request)).data,
            },
            status=status.HTTP_200_OK
        )

    def delete(self, request, pk, *args, **kwargs):
        try:
            test = DiagnosticTest.objects.get(pk=pk)
        except DiagnosticTest.DoesNotExist:
            return Response(
                {"success": False, "message": "Diagnostic test not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        test_name = test.name
        test.delete()
        return Response(
            {
                "success": True,
                "message": f"Diagnostic test '{test_name}' deleted successfully.",
            },
            status=status.HTTP_200_OK
        )


class HealthPackageListView(APIView):
    """
    API endpoint: Browse all health packages and create new packages.
    """
    permission_classes = [AllowAny]

    def get(self, request, *args, **kwargs):
        is_admin_endpoint = request.path.startswith('/api/admin/')
        if is_admin_endpoint or request.query_params.get('include_all') in ['true', '1']:
            queryset = HealthPackage.objects.all().prefetch_related('tests')
            is_avail = request.query_params.get('is_available')
            if is_avail is not None:
                queryset = queryset.filter(is_available=is_avail.lower() in ['true', '1'])
        else:
            queryset = HealthPackage.objects.filter(is_available=True).prefetch_related('tests')

        search = request.query_params.get('search')
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) |
                Q(code__icontains=search) |
                Q(description__icontains=search)
            )

        serializer = HealthPackageSerializer(queryset, many=True)
        return Response(
            {
                "success": True,
                "count": queryset.count(),
                "packages": serializer.data,
                "results": serializer.data,
            },
            status=status.HTTP_200_OK
        )

    def post(self, request, *args, **kwargs):
        test_ids = request.data.get('test_ids', [])
        serializer = HealthPackageSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {"success": False, "errors": serializer.errors, "message": "Failed to create health package."},
                status=status.HTTP_400_BAD_REQUEST
            )
        package = serializer.save()
        if test_ids:
            package.tests.set(test_ids)

        return Response(
            {
                "success": True,
                "message": f"Health package '{package.name}' created successfully.",
                "package": HealthPackageSerializer(package).data,
            },
            status=status.HTTP_201_CREATED
        )


class HealthPackageDetailView(APIView):
    """
    API endpoint: Retrieve, update, or remove health packages.
    """
    permission_classes = [AllowAny]

    def get(self, request, pk, *args, **kwargs):
        try:
            package = HealthPackage.objects.prefetch_related('tests').get(pk=pk)
        except HealthPackage.DoesNotExist:
            return Response(
                {"success": False, "message": "Health package not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        serializer = HealthPackageSerializer(package)
        return Response(
            {
                "success": True,
                "package": serializer.data,
            },
            status=status.HTTP_200_OK
        )

    def put(self, request, pk, *args, **kwargs):
        try:
            package = HealthPackage.objects.get(pk=pk)
        except HealthPackage.DoesNotExist:
            return Response(
                {"success": False, "message": "Health package not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        serializer = HealthPackageSerializer(package, data=request.data)
        if not serializer.is_valid():
            return Response(
                {"success": False, "errors": serializer.errors, "message": "Failed to update package."},
                status=status.HTTP_400_BAD_REQUEST
            )
        updated_package = serializer.save()
        if 'test_ids' in request.data:
            updated_package.tests.set(request.data.get('test_ids', []))

        return Response(
            {
                "success": True,
                "message": f"Health package '{updated_package.name}' updated successfully.",
                "package": HealthPackageSerializer(updated_package).data,
            },
            status=status.HTTP_200_OK
        )

    def patch(self, request, pk, *args, **kwargs):
        try:
            package = HealthPackage.objects.get(pk=pk)
        except HealthPackage.DoesNotExist:
            return Response(
                {"success": False, "message": "Health package not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        serializer = HealthPackageSerializer(package, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(
                {"success": False, "errors": serializer.errors, "message": "Failed to update package."},
                status=status.HTTP_400_BAD_REQUEST
            )
        updated_package = serializer.save()
        if 'test_ids' in request.data:
            updated_package.tests.set(request.data.get('test_ids', []))

        return Response(
            {
                "success": True,
                "message": f"Health package '{updated_package.name}' updated successfully.",
                "package": HealthPackageSerializer(updated_package).data,
            },
            status=status.HTTP_200_OK
        )

    def delete(self, request, pk, *args, **kwargs):
        try:
            package = HealthPackage.objects.get(pk=pk)
        except HealthPackage.DoesNotExist:
            return Response(
                {"success": False, "message": "Health package not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        package_name = package.name
        package.delete()
        return Response(
            {
                "success": True,
                "message": f"Health package '{package_name}' deleted successfully.",
            },
            status=status.HTTP_200_OK
        )



class DiagnosticTestImportView(APIView):
    """
    POST /api/admin/tests/import/   (multipart)

      file               .csv or .xlsx (required)
      dry_run            true (default) -> preview only; false -> write
      mode               upsert (default: create new, update existing by code) | create_only
      create_categories  true (default) -> unknown category names are created
      default_category   category id for rows without one (optional)
      skip_invalid       true (default) -> import valid rows, report the rest;
                         false -> import nothing if any row has errors

    Always returns a per-row report: action (create | update | unchanged | skip | error),
    errors, warnings and, for updates, the fields that change.
    """
    permission_classes = [IsCatalogueAdmin]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, *args, **kwargs):
        upload = request.FILES.get('file')
        if upload is None:
            return Response({"success": False, "message": "Attach a .csv or .xlsx file in the 'file' field."},
                            status=status.HTTP_400_BAD_REQUEST)

        default_category = None
        default_id = request.data.get('default_category')
        if default_id not in (None, '', 'null'):
            default_category = Category.objects.filter(pk=default_id).first() if str(default_id).isdigit() else None
            if default_category is None:
                return Response({"success": False, "message": "default_category does not exist.",
                                 "errors": {"default_category": ["Unknown category."]}},
                                status=status.HTTP_400_BAD_REQUEST)

        dry_run = _flag(request.data.get('dry_run'), True)
        try:
            report = importer.run_import(
                upload,
                dry_run=dry_run,
                mode=(request.data.get('mode') or 'upsert').strip().lower(),
                create_categories=_flag(request.data.get('create_categories'), True),
                default_category=default_category,
                skip_invalid=_flag(request.data.get('skip_invalid'), True),
            )
        except importer.ImportFileError as exc:
            return Response({"success": False, "message": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except importer.ImportConflict as exc:
            return Response({"success": False, "message": str(exc)}, status=status.HTTP_409_CONFLICT)

        if dry_run:
            s = report['summary']
            report['message'] = (f"{s['create']} new, {s['update']} to update, {s['unchanged']} unchanged, "
                                 f"{s['skip']} skipped, {s['error']} with errors.")
        ok = dry_run or report.get('committed', False)
        return Response({"success": ok, **report},
                        status=status.HTTP_200_OK if ok else status.HTTP_400_BAD_REQUEST)


class DiagnosticTestImportTemplateView(APIView):
    """GET /api/admin/tests/import/template/ -> CSV with every supported column and two examples."""
    permission_classes = [IsCatalogueAdmin]

    def get(self, request, *args, **kwargs):
        res = HttpResponse(importer.template_csv(), content_type='text/csv; charset=utf-8')
        res['Content-Disposition'] = 'attachment; filename="test-import-template.csv"'
        return res
