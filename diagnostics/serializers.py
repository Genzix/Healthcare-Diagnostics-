import re
from decimal import Decimal
from rest_framework import serializers
from .models import Category, DiagnosticTest, HealthPackage
from .sample_types import SAMPLE_TYPE_CODES, parse_sample_types

LEGACY_MRP_TAG = re.compile(r'\[MRP:\s*([0-9.]+)\]')


class SampleTypesField(serializers.Field):
    """
    Accepts ["BLOOD", "URINE"], "Blood, Urine" or a single legacy "BLOOD".
    Always returns an ordered, de-duplicated list of codes (primary first).
    """
    default_error_messages = {
        'empty': 'Choose at least one sample type.',
        'unknown': 'Unknown sample type(s): {values}. Use one of: {choices}.',
    }

    def to_internal_value(self, data):
        codes, unknown = parse_sample_types(data)
        if unknown:
            self.fail('unknown', values=', '.join(unknown), choices=', '.join(SAMPLE_TYPE_CODES))
        if not codes:
            self.fail('empty')
        return codes

    def to_representation(self, value):
        return list(value or [])


class CategorySerializer(serializers.ModelSerializer):
    # Listable tests (see CategoryListView). Annotated by the list view; a lone category
    # (e.g. the create response) is counted directly.
    tests_count = serializers.SerializerMethodField()
    total_tests = serializers.SerializerMethodField()

    class Meta:
        model = Category
        fields = ['id', 'name', 'slug', 'description', 'icon', 'is_active', 'tests_count', 'total_tests']

    def get_tests_count(self, obj):
        n = getattr(obj, 'public_tests', None)
        return n if n is not None else obj.tests.filter(is_available=True, merged_into__isnull=True).count()

    def get_total_tests(self, obj):
        n = getattr(obj, 'total_tests', None)
        return n if n is not None else obj.tests.count()


class DiagnosticTestSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source='category.name', read_only=True)
    price = serializers.DecimalField(source='base_price', max_digits=10, decimal_places=2, required=False)
    selling_price = serializers.DecimalField(source='base_price', max_digits=10, decimal_places=2, required=False, write_only=True)
    test_name = serializers.CharField(source='name', required=False, write_only=True)
    test_code = serializers.CharField(source='code', required=False, write_only=True)
    sample_types = SampleTypesField(required=False)
    sample_type = serializers.CharField(read_only=True)
    mrp = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True, min_value=Decimal('0'))
    lab_price = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True, min_value=Decimal('0'))
    discount = serializers.SerializerMethodField()
    status = serializers.SerializerMethodField()
    report_turnaround = serializers.CharField(required=False, write_only=True)
    test_preparation_instructions = serializers.CharField(source='preparation_instructions', required=False, write_only=True)
    active = serializers.BooleanField(source='is_available', required=False, write_only=True)
    is_active = serializers.BooleanField(source='is_available', required=False, write_only=True)
    featured = serializers.BooleanField(required=False, default=False, write_only=True)
    show_on_homepage = serializers.BooleanField(required=False, default=False, write_only=True)

    class Meta:
        model = DiagnosticTest
        fields = [
            'id',
            'name',
            'test_name',
            'code',
            'test_code',
            'category',
            'category_name',
            'description',
            'sample_type',
            'sample_types',
            'sample_details',
            'fasting_required',
            'fasting_duration_hours',
            'turnaround_time_hours',
            'report_turnaround',
            'preparation_instructions',
            'test_preparation_instructions',
            'base_price',
            'price',
            'selling_price',
            'mrp',
            'lab_price',
            'discount',
            'status',
            'is_available',
            'merged_into',
            'active',
            'is_active',
            'featured',
            'show_on_homepage',
            'created_at',
            'updated_at',
        ]
        extra_kwargs = {
            'base_price': {'required': False},
            'name': {'required': False},
            'code': {'required': False},
            'description': {'required': False, 'allow_blank': True},
            'merged_into': {'read_only': True},
        }

    def to_internal_value(self, data):
        data = data.copy() if hasattr(data, 'copy') else dict(data)

        # 1. Alias: name / test_name
        if not data.get('name') and data.get('test_name'):
            data['name'] = data['test_name']

        # 2. Alias: code / test_code / auto-generate
        if not data.get('code'):
            if data.get('test_code'):
                data['code'] = data['test_code']
            elif data.get('name'):
                words = [w[:3].upper() for w in data['name'].split() if w]
                prefix = '-'.join(words[:2]) if words else 'TST'
                import random
                data['code'] = f"{prefix}-{random.randint(100, 999)}"

        # 3. Alias: price / selling_price / base_price
        if not data.get('base_price'):
            if data.get('selling_price') is not None:
                data['base_price'] = data['selling_price']
            elif data.get('price') is not None:
                data['base_price'] = data['price']
            elif data.get('mrp') is not None:
                data['base_price'] = data['mrp']

        # 4. Alias: active / is_active / is_available
        if 'is_available' not in data:
            if 'active' in data:
                data['is_available'] = data['active']
            elif 'is_active' in data:
                data['is_available'] = data['is_active']

        # 5. Alias: legacy single `sample_type` feeds the `sample_types` list
        if data.get('sample_types') in (None, '') and data.get('sample_type') not in (None, ''):
            data['sample_types'] = data['sample_type']
        if hasattr(data, 'getlist') and len(data.getlist('sample_types')) > 1:
            data['sample_types'] = data.getlist('sample_types')   # multipart: repeated keys

        # 6. Alias: report_turnaround -> turnaround_time_hours
        if 'turnaround_time_hours' not in data and 'report_turnaround' in data:
            rt = str(data['report_turnaround']).lower()
            m = re.search(r'(\d+)', rt)
            if m:
                data['turnaround_time_hours'] = int(m.group(1))
            elif 'same day' in rt:
                data['turnaround_time_hours'] = 8
            else:
                data['turnaround_time_hours'] = 24

        # 7. Category lookup / auto-resolution
        cat = data.get('category')
        if isinstance(cat, str) and not cat.isdigit():
            c_obj = Category.objects.filter(name__iexact=cat).first()
            if not c_obj:
                c_obj = Category.objects.filter(slug__iexact=cat).first()
            if not c_obj:
                c_obj = Category.objects.create(name=cat)
            data['category'] = c_obj.id

        # 8. Blank price fields mean "not set"
        for key in ('mrp', 'lab_price'):
            if key in data and data[key] in ('', None):
                data[key] = None

        return super().to_internal_value(data)

    def validate(self, attrs):
        inst = self.instance
        price = attrs.get('base_price', getattr(inst, 'base_price', None))
        mrp = attrs['mrp'] if 'mrp' in attrs else getattr(inst, 'mrp', None)
        if price is not None and mrp is not None and mrp < price:
            raise serializers.ValidationError({'mrp': 'MRP cannot be lower than the selling price.'})
        self._check_duplicate(attrs)
        return attrs

    def _check_duplicate(self, attrs):
        """
        One master test per real test: "CBC" can't be added next to "Complete Blood Count (CBC)".
        A lab's own code for it belongs on the partner menu. Send allow_duplicate=true to override.
        """
        name = attrs.get('name')
        if not name or (self.instance is not None and name == self.instance.name):
            return
        raw = getattr(self, 'initial_data', {}) or {}
        if str(raw.get('allow_duplicate', '')).strip().lower() in ('1', 'true', 'yes', 'on'):
            return
        from .dedupe import brief, catalogue_index
        same = catalogue_index().strong(name, exclude=getattr(self.instance, 'pk', None))
        if same:
            first = same[0]
            raise serializers.ValidationError({
                'name': [f'"{name}" is already in the catalogue as "{first["name"]}" (code {first["code"]}). '
                         f'Add the lab\'s own code on that partner\'s menu instead, or send allow_duplicate=true.'],
                'duplicate_of': [brief(t) for t in same],
            })

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data['sample_types'] = instance.sample_types or ([instance.sample_type] if instance.sample_type else [])
        data['mrp'] = self.get_mrp(instance)
        # B2B pricing is internal: only admin views opt in.
        if not self.context.get('include_internal'):
            data.pop('lab_price', None)
        return data

    def create(self, validated_data):
        validated_data.pop('featured', None)
        validated_data.pop('show_on_homepage', None)
        return super().create(validated_data)

    def update(self, instance, validated_data):
        validated_data.pop('featured', None)
        validated_data.pop('show_on_homepage', None)
        return super().update(instance, validated_data)

    def get_mrp(self, obj):
        if obj.mrp is not None:
            return float(obj.mrp)
        if obj.description:
            m = LEGACY_MRP_TAG.search(obj.description)
            if m:
                try:
                    return float(m.group(1))
                except ValueError:
                    pass
        base = float(obj.base_price) if obj.base_price else 0.0
        return round(base * 1.5, 2)

    def get_discount(self, obj):
        base = float(obj.base_price) if obj.base_price else 0.0
        mrp = self.get_mrp(obj)
        if mrp and mrp > base:
            pct = round(((mrp - base) / mrp) * 100, 2)
            return f"{pct:g}%"
        return "0%"

    def get_status(self, obj):
        return "Active" if obj.is_available else "Inactive"


class DiagnosticTestSimpleSerializer(serializers.ModelSerializer):
    class Meta:
        model = DiagnosticTest
        fields = ['id', 'name', 'code', 'sample_type', 'sample_types', 'fasting_required', 'base_price']


class HealthPackageSerializer(serializers.ModelSerializer):
    tests = DiagnosticTestSimpleSerializer(many=True, read_only=True)
    tests_count = serializers.IntegerField(source='tests.count', read_only=True)
    discount_percentage = serializers.SerializerMethodField()

    class Meta:
        model = HealthPackage
        fields = [
            'id',
            'name',
            'code',
            'description',
            'tests',
            'tests_count',
            'price',
            'market_price',
            'discount_percentage',
            'preparation_instructions',
            'is_available',
            'created_at',
            'updated_at',
        ]

    def get_discount_percentage(self, obj):
        if obj.market_price and obj.price and obj.market_price > obj.price:
            discount = ((obj.market_price - obj.price) / obj.market_price) * 100
            return round(discount, 1)
        return 0.0


class HealthPackageCreateUpdateSerializer(serializers.ModelSerializer):
    test_ids = serializers.ListField(
        child=serializers.IntegerField(),
        write_only=True,
        required=False,
        help_text="List of DiagnosticTest IDs to include in this package"
    )

    class Meta:
        model = HealthPackage
        fields = [
            'id',
            'name',
            'code',
            'description',
            'test_ids',
            'price',
            'market_price',
            'preparation_instructions',
            'is_available',
        ]

    def create(self, validated_data):
        test_ids = validated_data.pop('test_ids', [])
        package = HealthPackage.objects.create(**validated_data)
        if test_ids:
            tests = DiagnosticTest.objects.filter(id__in=test_ids)
            package.tests.set(tests)
        return package

    def update(self, instance, validated_data):
        test_ids = validated_data.pop('test_ids', None)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        if test_ids is not None:
            tests = DiagnosticTest.objects.filter(id__in=test_ids)
            instance.tests.set(tests)
        return instance
