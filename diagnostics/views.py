from collections import Counter

from django.db.models import Count, Q
from django.http import HttpResponse
from rest_framework import status
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny, BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from . import dedupe, importer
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


def _area_availability(kind, items, request):
    """
    (availability, hide, partners) for the caller's ?city= / ?pincode=: the one rule that
    decides which catalogue items a patient sees. The catalogue list and the category
    counts both go through it, so a chip never promises tests the list then hides.
    """
    from partners import menu as partner_menu

    qp = request.query_params
    city, pincode = qp.get('city') or '', qp.get('pincode') or qp.get('service_pincode') or ''
    partners = partner_menu.active_partners(city, pincode)
    avail = partner_menu.availability(kind, items, partners)
    hide = not _flag(qp.get('include_unavailable'), False) and bool(partners or city.strip() or pincode.strip())
    return avail, hide, partners


def _public_tests():
    return DiagnosticTest.objects.filter(is_available=True, merged_into__isnull=True)


def _with_availability(kind, items, data, request):
    """
    Patient catalogue: one row per master item, with how many labs sell it and the price range
    across them (?city= / ?pincode= narrow it to nearby labs). Items no lab sells are hidden
    once labs exist (or a location is given); ?include_unavailable=true shows them.
    ?sort=price orders by the lowest lab price.
    """
    qp = request.query_params
    avail, hide, partners = _area_availability(kind, items, request)

    rows = []
    for item, row in zip(items, data):
        a = avail[item.pk]
        if hide and not a['labs']:
            continue
        row = dict(row)
        row['availability'] = a
        row['labs_count'] = a['labs']
        row['price_from'] = a['price_from']
        rows.append(row)
    if (qp.get('sort') or '').lower() in ('price', 'price_asc'):
        rows.sort(key=lambda r: (r['price_from'] is None, r['price_from'] or 0))
    elif (qp.get('sort') or '').lower() == 'price_desc':
        rows.sort(key=lambda r: (r['price_from'] is None, -(r['price_from'] or 0)))
    return rows, {"labs_in_area": len(partners)}


class _ShowAll:
    """Request wrapper for a single item: never hide it, keep the caller's city / pincode."""

    def __init__(self, request):
        self.query_params = {**request.query_params.dict(), 'include_unavailable': 'true'}


class CategoryListView(APIView):
    """
    API endpoint: Browse and create diagnostic test categories.
    """
    permission_classes = [AllowAny]

    def get(self, request, *args, **kwargs):
        """
        tests_count is what the patient catalogue would list for the category: available,
        not merged into another test and, with ?listed=true, sold by a lab in the caller's
        ?city= / ?pincode= (same rule as /api/tests/). total_tests counts every linked test.

        ?listed=true  patient view: area-aware counts, empty categories dropped,
                      biggest first. Without it every active category is returned (admin).
        """
        listed = _flag(request.query_params.get('listed'), False)
        categories = list(
            Category.objects.filter(is_active=True).annotate(
                total_tests=Count('tests', distinct=True),
                public_tests=Count('tests', filter=Q(tests__is_available=True, tests__merged_into__isnull=True), distinct=True),
            )
        )

        if listed:
            tests = list(_public_tests().filter(category__isnull=False))
            avail, hide, partners = _area_availability('test', tests, request)
            per_cat = Counter(t.category_id for t in tests if not hide or avail[t.pk]['labs'])
            for c in categories:
                c.public_tests = per_cat.get(c.pk, 0)
            categories = sorted((c for c in categories if c.public_tests), key=lambda c: (-c.public_tests, c.name.lower()))
            extra = {"labs_in_area": len(partners)}
        else:
            extra = {}

        data = CategorySerializer(categories, many=True).data
        return Response(
            {"success": True, "count": len(data), **extra, "categories": data},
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
        is_public = not (is_admin_endpoint or request.query_params.get('include_all') in ['true', '1'])
        if not is_public:
            queryset = DiagnosticTest.objects.all().select_related('category')
            is_avail = request.query_params.get('is_available')
            if is_avail is not None:
                queryset = queryset.filter(is_available=is_avail.lower() in ['true', '1'])
        else:
            queryset = _public_tests().select_related('category')

        search = (request.query_params.get('search') or '').strip()
        if search:
            # A lab's own code ("1MD-HYD-CBC", "HM001") finds the one master test it maps to.
            queryset = queryset.filter(
                Q(name__icontains=search) |
                Q(code__icontains=search) |
                Q(description__icontains=search) |
                Q(partner_pricings__code__iexact=search)
            ).distinct()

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

        tests = list(queryset)
        data = DiagnosticTestSerializer(tests, many=True, context={'include_internal': is_admin_endpoint}).data
        extra = {}
        if is_public:
            data, extra = _with_availability('test', tests, data, request)
        return Response(
            {
                "success": True,
                "count": len(data),
                **extra,
                "tests": data,
                "results": data,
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

        merged_from = None
        if not _is_admin_path(request):
            hops = 0
            while test.merged_into_id and hops < 10:   # old link to a merged duplicate
                merged_from, hops = merged_from or test.pk, hops + 1
                test = DiagnosticTest.objects.select_related('category').get(pk=test.merged_into_id)

        data = DiagnosticTestSerializer(test, context=_ctx(request)).data
        if not _is_admin_path(request):
            [data], _ = _with_availability('test', [test], [data], _ShowAll(request))
        body = {"success": True, "test": data}
        if merged_from:
            body["merged_from"] = merged_from
        return Response(body, status=status.HTTP_200_OK)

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

        search = (request.query_params.get('search') or '').strip()
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) |
                Q(code__icontains=search) |
                Q(description__icontains=search) |
                Q(partner_pricings__code__iexact=search)
            ).distinct()

        packages = list(queryset)
        data = HealthPackageSerializer(packages, many=True).data
        extra = {}
        if not (request.path.startswith('/api/admin/') or request.query_params.get('include_all') in ['true', '1']):
            data, extra = _with_availability('package', packages, data, request)
        return Response(
            {
                "success": True,
                "count": len(data),
                **extra,
                "packages": data,
                "results": data,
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
      on_duplicate       block (default) -> a new code whose test is already in the catalogue
                         under another name/code is not created (action "duplicate");
                         create -> create it anyway, with a warning

    Always returns a per-row report: action (create | update | unchanged | skip | duplicate | error),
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
                on_duplicate=(request.data.get('on_duplicate') or 'block').strip().lower(),
            )
        except importer.ImportFileError as exc:
            return Response({"success": False, "message": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except importer.ImportConflict as exc:
            return Response({"success": False, "message": str(exc)}, status=status.HTTP_409_CONFLICT)

        if dry_run:
            s = report['summary']
            report['message'] = (f"{s['create']} new, {s['update']} to update, {s['unchanged']} unchanged, "
                                 f"{s['skip']} skipped, {s['duplicate']} duplicate(s) of existing tests, "
                                 f"{s['error']} with errors.")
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


class DiagnosticTestDuplicatesView(APIView):
    """
    GET /api/admin/tests/duplicates/ -> master tests that are the same real-world test.

      groups    strong matches (same name after normalising, or a declared alias / acronym):
                merge each with POST /api/admin/tests/merge/
      possible  near-identical names (likely typos): check by hand
    """
    permission_classes = [IsCatalogueAdmin]

    def get(self, request, *args, **kwargs):
        from django.db.models import Count
        groups, possible = dedupe.duplicate_groups()
        ids = {t['id'] for g in groups for t in g} | {i for pair in possible for i in pair}
        stats = {
            t['id']: t for t in DiagnosticTest.objects.filter(pk__in=ids).annotate(
                partners=Count('partner_pricings', distinct=True), bookings=Count('booking_items', distinct=True),
            ).values('id', 'code', 'name', 'is_available', 'partners', 'bookings')
        }

        def suggest(group):
            # Keep the one most in use: bookings, then partner rows, then active, then oldest.
            return max(group, key=lambda t: (t['bookings'], t['partners'], t['is_available'], -t['id']))['id']

        out = []
        for g in groups:
            rows = [stats[t['id']] for t in g]
            keep = suggest(rows)
            out.append({'suggested_keep': keep, 'merge': [r['id'] for r in rows if r['id'] != keep], 'tests': rows})
        return Response({
            "success": True,
            "groups_count": len(out),
            "groups": out,
            "possible": [{'tests': [stats[a], stats[b]]} for a, b in possible],
        }, status=status.HTTP_200_OK)


class DiagnosticTestMergeView(APIView):
    """
    POST /api/admin/tests/merge/  {"keep": 12, "merge": [40, 57], "dry_run": true}

    Folds duplicates into one master test. Each partner keeps its own code and prices
    (its row moves to the kept test); packages and past bookings follow; duplicates are
    hidden with merged_into set so old links still open the kept test. dry_run defaults to true.
    """
    permission_classes = [IsCatalogueAdmin]

    def post(self, request, *args, **kwargs):
        merge = request.data.get('merge')
        if not isinstance(merge, (list, tuple)):
            merge = [m for m in str(merge or '').split(',') if m.strip()]
        try:
            report = dedupe.merge_tests(request.data.get('keep'), merge,
                                        dry_run=_flag(request.data.get('dry_run'), True))
        except dedupe.MergeError as exc:
            return Response({"success": False, "message": exc.message}, status=exc.status)
        n = len(report['merged'])
        verb = 'Would merge' if report['dry_run'] else 'Merged'
        report['message'] = (f"{verb} {n} test(s) into {report['keep']['code']}: "
                             f"{len(report['partner_codes_moved'])} partner code(s) moved, "
                             f"{len(report['partner_conflicts'])} conflict(s) kept as-is.")
        return Response({"success": True, **report}, status=status.HTTP_200_OK)
