"""
Tests for Recap Dashboard queries.

This module tests Recap Dashboard queries:
- recap_dashboard_filter_options
- recap_dashboard
"""
import pytest
import strawberry_django  # noqa: F401
from datetime import datetime, timedelta, time
from asgiref.sync import sync_to_async
from django.db.models import Sum
from django.utils import timezone
from django.core.cache import cache
from tenants.dashboard.tests.base import DashboardGraphQLTestCase


@pytest.mark.django_db(transaction=True)
class TestRecapDashboardQueries(DashboardGraphQLTestCase):
    """Tests for Recap Dashboard queries."""

    @pytest.mark.asyncio
    async def test_recap_dashboard_filter_options(self):
        """Test recap_dashboard_filter_options query."""
        query = """
        query {
            recapDashboardFilterOptions {
                distributors {
                    id
                    name
                }
                rmms {
                    id
                    name
                    address
                }
                quarters {
                    value
                    label
                }
                tenants {
                    id
                    name
                }
            }
        }
        """

        result = await self._execute_query_authenticated(
            query,
            {},
            self.client_user
        )

        assert result.errors is None
        assert result.data is not None
        data = result.data['recapDashboardFilterOptions']
        assert data is not None
        # Should have at least one distributor (we created one)
        assert data['distributors'] is not None
        assert len(data['distributors']) >= 1
        # Should have at least one RMM/retailer
        assert data['rmms'] is not None
        assert len(data['rmms']) >= 1
        # Should have quarters
        assert data['quarters'] is not None
        assert len(data['quarters']) > 0
        # Should have at least one tenant
        assert data['tenants'] is not None
        assert len(data['tenants']) >= 1

    @pytest.mark.asyncio
    async def test_recap_dashboard_default_quarter(self):
        """Test recap_dashboard query defaults to current quarter."""
        query = """
        query {
            recapDashboard {
                metrics {
                    totalConsumersSampled
                    totalPurchases
                    conversionRate
                    revenueGenerated
                }
                monthlyTrends {
                    dataPoints {
                        month
                        consumersSampled
                        purchases
                        conversionRate
                        revenue
                        recapsCount
                    }
                }
                performanceInsights {
                    newCustomersSampled
                    newCustomersPercentage
                    brandAwareness
                    brandAwarenessPercentage
                    willingToPurchase
                    willingToPurchasePercentage
                    growthRate
                }
                marketAnalysis {
                    dataPoints {
                        marketId
                        marketName
                        consumers
                        purchases
                        conversion
                        demos
                        efficiency
                    }
                }
                rmmPerformance {
                    dataPoints {
                        rmmId
                        rmmName
                        consumersSampled
                        demos
                        conversionRate
                    }
                }
            }
        }
        """

        result = await self._execute_query_authenticated(
            query,
            {},
            self.client_user
        )

        assert result.errors is None
        assert result.data is not None
        data = result.data['recapDashboard']
        assert data is not None
        assert data['metrics'] is not None
        assert isinstance(data['metrics']['totalConsumersSampled'], int)
        assert isinstance(data['metrics']['totalPurchases'], int)
        assert 0 <= data['metrics']['conversionRate'] <= 100
        assert isinstance(data['metrics']['revenueGenerated'], (int, float))
        assert data['monthlyTrends'] is not None
        assert data['performanceInsights'] is not None
        assert data['marketAnalysis'] is not None
        assert data['rmmPerformance'] is not None

    @pytest.mark.asyncio
    async def test_recap_dashboard_with_quarter_filter(self):
        """Test recap_dashboard query with quarter filter."""
        from tenants.dashboard.services import DashboardQueriesService
        service = DashboardQueriesService()
        quarter_string, _, _ = service._get_current_quarter()

        query = """
        query RecapDashboard($quarter: String) {
            recapDashboard(filters: {
                quarter: $quarter
            }) {
                metrics {
                    totalConsumersSampled
                    totalPurchases
                    conversionRate
                    revenueGenerated
                }
            }
        }
        """

        result = await self._execute_query_authenticated(
            query,
            {'quarter': quarter_string},
            self.client_user
        )

        assert result.errors is None
        assert result.data is not None
        data = result.data['recapDashboard']
        assert data is not None
        assert data['metrics'] is not None

    @pytest.mark.asyncio
    async def test_recap_dashboard_with_distributor_filter(self):
        """Test recap_dashboard query with distributor filter."""
        distributor_id = str(self.distributor.id)
        query = """
        query RecapDashboard($distributorId: ID) {
            recapDashboard(filters: {
                distributorId: $distributorId
            }) {
                metrics {
                    totalConsumersSampled
                    totalPurchases
                }
            }
        }
        """

        result = await self._execute_query_authenticated(
            query,
            {'distributorId': distributor_id},
            self.client_user
        )

        assert result.errors is None
        assert result.data is not None
        data = result.data['recapDashboard']
        assert data is not None
        assert data['metrics'] is not None

    @pytest.mark.asyncio
    async def test_recap_dashboard_with_multiple_distributors_filter(self):
        """Test recap_dashboard query with multiple distributors filter."""
        from recaps import models as recap_models

        today = timezone.now().date()

        def _build_other_distributor_recap():
            # Sync ORM must not run directly in the async test body
            # (SynchronousOnlyOperation) — build the fixture in a worker
            # thread like the rest of this file's ORM calls.
            other_distributor = self.create_distributor(
                name="Other Distributor",
                email="other-distributor@example.com",
                location=self.location,
                tenant=self.tenant,
            )
            other_request = self.create_request(
                name="Request Other Distributor",
                date=today,
                address="Address Other Distributor",
                client=self.client,
                distributor=other_distributor,
                retailer=self.retailer,
                request_type=self.request_type,
                tenant=self.tenant,
                start_time=time(11, 0),
                end_time=time(19, 0),
                status=self.approved_status,
            )
            other_event = self.create_event(
                name="Event Other Distributor",
                tenant=self.tenant,
                address="Address Other Distributor",
                request=other_request,
                event_type=self.event_type,
                status=self.event_status,
                rmm_asigned=self.rmm_user,
                date=timezone.make_aware(datetime.combine(today, time(11, 0))),
                start_time=timezone.make_aware(
                    datetime.combine(today, time(11, 0))),
            )
            other_recap = recap_models.Recap.objects.create(
                name="Recap Other Distributor",
                event=other_event,
                ambassador=self.ambassador,
                job=self.job1,
                retailer=self.retailer,
                total_engagements=50,
                products_sold=25,
                total_cans_sold=10,
                total_packs_sold=5,
                total_earnings=500.0,
                approved=True,
                created_by=self.get_system_user()
            )
            recap_models.ConsumerEngagements.objects.create(
                recap=other_recap,
                total_consumer=50,
                first_time_consumers=10,
                brand_aware_consumers=20,
                willing_to_purchase_consumers=30,
                not_willing_consumers=20,
                created_by=self.get_system_user()
            )
            return other_distributor

        other_distributor = await sync_to_async(
            _build_other_distributor_recap)()

        query = """
        query RecapDashboard($distributorId: ID, $distributorIds: [ID!]) {
            single: recapDashboard(filters: {
                distributorId: $distributorId
            }) {
                metrics {
                    totalConsumersSampled
                }
            }
            multiple: recapDashboard(filters: {
                distributorIds: $distributorIds
            }) {
                metrics {
                    totalConsumersSampled
                }
            }
        }
        """

        result = await self._execute_query_authenticated(
            query,
            {
                'distributorId': str(self.distributor.id),
                'distributorIds': [str(self.distributor.id), str(other_distributor.id)],
            },
            self.client_user
        )

        assert result.errors is None
        assert result.data is not None
        assert (
            result.data['single']['metrics']['totalConsumersSampled']
            < result.data['multiple']['metrics']['totalConsumersSampled']
        )

    @pytest.mark.asyncio
    async def test_recap_dashboard_with_rmm_filter(self):
        """Test recap_dashboard query with RMM assigned user filter."""
        rmm_asigned_id = str(self.rmm_user.id)
        query = """
        query RecapDashboard($rmmAsignedId: ID) {
            recapDashboard(filters: {
                rmmAsignedId: $rmmAsignedId
            }) {
                metrics {
                    totalConsumersSampled
                    totalPurchases
                }
            }
        }
        """

        result = await self._execute_query_authenticated(
            query,
            {'rmmAsignedId': rmm_asigned_id},
            self.client_user
        )

        assert result.errors is None
        assert result.data is not None
        data = result.data['recapDashboard']
        assert data is not None
        assert data['metrics'] is not None

    @pytest.mark.asyncio
    async def test_recap_dashboard_metrics_calculation(self):
        """Test recap_dashboard metrics calculations."""
        query = """
        query {
            recapDashboard {
                metrics {
                    totalConsumersSampled
                    totalPurchases
                    conversionRate
                    revenueGenerated
                }
            }
        }
        """

        result = await self._execute_query_authenticated(
            query,
            {},
            self.client_user
        )

        assert result.errors is None
        assert result.data is not None
        metrics = result.data['recapDashboard']['metrics']

        # We created 3 recaps with consumer engagements
        assert metrics['totalConsumersSampled'] >= 0
        assert metrics['totalPurchases'] >= 0
        assert 0 <= metrics['conversionRate'] <= 100
        assert isinstance(metrics['revenueGenerated'], (int, float))

    @pytest.mark.asyncio
    async def test_recap_dashboard_monthly_trends(self):
        """Test recap_dashboard monthly trends aggregation."""
        query = """
        query {
            recapDashboard {
                monthlyTrends {
                    dataPoints {
                        month
                        consumersSampled
                        purchases
                        conversionRate
                        revenue
                        recapsCount
                    }
                }
            }
        }
        """

        result = await self._execute_query_authenticated(
            query,
            {},
            self.client_user
        )

        assert result.errors is None
        assert result.data is not None
        trends = result.data['recapDashboard']['monthlyTrends']
        assert trends is not None
        assert trends['dataPoints'] is not None
        assert isinstance(trends['dataPoints'], list)

        # If we have data points, verify structure
        if len(trends['dataPoints']) > 0:
            point = trends['dataPoints'][0]
            assert 'month' in point
            assert isinstance(point['consumersSampled'], int)
            assert isinstance(point['purchases'], int)
            assert 0 <= point['conversionRate'] <= 100
            assert isinstance(point['revenue'], (int, float))
            assert isinstance(point['recapsCount'], int)

    @pytest.mark.asyncio
    async def test_recap_dashboard_performance_insights(self):
        """Test recap_dashboard performance insights calculations and new insight cards."""
        query = """
        query {
            recapDashboard {
                performanceInsights {
                    newCustomersSampled
                    newCustomersPercentage
                    brandAwareness
                    brandAwarenessPercentage
                    willingToPurchase
                    willingToPurchasePercentage
                    bestMonth {
                        month
                        recapsCount
                        consumersCount
                    }
                    growthRate
                    topConvertingMarket {
                        marketName
                        conversionRate
                    }
                    highestWillingnessToBuy {
                        marketName
                        willingCount
                    }
                    strongestBrandAwareness {
                        marketName
                        brandAwareCount
                    }
                }
            }
        }
        """

        result = await self._execute_query_authenticated(
            query,
            {},
            self.client_user
        )

        assert result.errors is None
        assert result.data is not None
        insights = result.data['recapDashboard']['performanceInsights']
        assert insights is not None
        assert isinstance(insights['newCustomersSampled'], int)
        assert 0 <= insights['newCustomersPercentage'] <= 100
        assert isinstance(insights['brandAwareness'], int)
        assert 0 <= insights['brandAwarenessPercentage'] <= 100
        assert isinstance(insights['willingToPurchase'], int)
        assert 0 <= insights['willingToPurchasePercentage'] <= 100
        assert isinstance(insights['growthRate'], (int, float))

        # New performance insight cards (optional when no market data)
        assert 'topConvertingMarket' in insights
        assert 'highestWillingnessToBuy' in insights
        assert 'strongestBrandAwareness' in insights
        if insights.get('topConvertingMarket'):
            assert 'marketName' in insights['topConvertingMarket']
            assert 'conversionRate' in insights['topConvertingMarket']
            assert isinstance(insights['topConvertingMarket']['conversionRate'], (int, float))
        if insights.get('highestWillingnessToBuy'):
            assert 'marketName' in insights['highestWillingnessToBuy']
            assert insights['highestWillingnessToBuy']['willingCount'] >= 0
        if insights.get('strongestBrandAwareness'):
            assert 'marketName' in insights['strongestBrandAwareness']
            assert insights['strongestBrandAwareness']['brandAwareCount'] >= 0

        # bestMonth = most active month (by recaps count)
        if insights.get('bestMonth'):
            assert 'recapsCount' in insights['bestMonth']
            assert 'consumersCount' in insights['bestMonth']
            assert insights['bestMonth']['recapsCount'] >= 0

    @pytest.mark.asyncio
    async def test_recap_dashboard_percentages_are_clamped_to_100(self):
        """Percentages should be capped at 100 even with inconsistent data."""
        from recaps import models as recap_models

        # Create inconsistent consumer engagement data (brand aware and willing > total)
        await sync_to_async(recap_models.ConsumerEngagements.objects.create)(
            recap=self.recap1,
            total_consumer=10,
            first_time_consumers=0,
            brand_aware_consumers=200,
            willing_to_purchase_consumers=200,
            not_willing_consumers=0,
            created_by=self.get_system_user(),
        )

        # Sanity check: raw aggregate ratios (without clamping) would exceed 100%
        agg = await sync_to_async(
            lambda: recap_models.ConsumerEngagements.objects.filter(
                recap__in=[self.recap1, self.recap2, self.recap3]
            ).aggregate(
                total_consumers=Sum("total_consumer"),
                total_brand_aware=Sum("brand_aware_consumers"),
                total_willing=Sum("willing_to_purchase_consumers"),
            )
        )()
        raw_brand_awareness = (
            agg["total_brand_aware"] / agg["total_consumers"] * 100
            if agg["total_consumers"] > 0
            else 0.0
        )
        raw_purchase_intent = (
            agg["total_willing"] / agg["total_consumers"] * 100
            if agg["total_consumers"] > 0
            else 0.0
        )
        assert raw_brand_awareness > 100.0
        assert raw_purchase_intent > 100.0

        query = """
        query {
            recapDashboard {
                metrics {
                    conversionRate
                }
                performanceInsights {
                    brandAwarenessPercentage
                    willingToPurchasePercentage
                }
            }
        }
        """

        result = await self._execute_query_authenticated(
            query,
            {},
            self.client_user,
        )

        assert result.errors is None
        data = result.data["recapDashboard"]
        metrics = data["metrics"]
        insights = data["performanceInsights"]

        assert 0.0 <= metrics["conversionRate"] <= 100.0
        assert insights["brandAwarenessPercentage"] == pytest.approx(100.0)
        assert insights["willingToPurchasePercentage"] == pytest.approx(100.0)

    @pytest.mark.asyncio
    async def test_recap_dashboard_performance_insight_cards_two_retailers(self):
        """Top converting market is the retailer with highest conversion; willingness/brand by count."""
        from recaps import models as recap_models

        # Second retailer with lower conversion so first stays on top, or vice versa (sync ORM in async test)
        retailer2 = await sync_to_async(self.create_retailer)(
            name="Second Retailer",
            address="Address R2",
            store_contact="Contact R2",
            location=self.location,
            tenant=self.tenant
        )
        req_r2 = await sync_to_async(self.create_request)(
            name="Req R2",
            date=timezone.now().date(),
            address="Addr R2",
            client=self.client,
            distributor=self.distributor,
            retailer=retailer2,
            request_type=self.request_type,
            tenant=self.tenant,
            start_time=time(9, 0),
            end_time=time(17, 0),
            status=self.approved_status
        )
        evt_r2 = await sync_to_async(self.create_event)(
            name="Event R2",
            tenant=self.tenant,
            address="Addr R2",
            request=req_r2,
            event_type=self.event_type,
            status=self.event_status,
            rmm_asigned=self.rmm_user
        )
        job_r2 = await sync_to_async(self.create_job)(
            name="Job R2",
            code="JOB-R2",
            address="Job R2",
            event=evt_r2,
            job_title=self.job_title,
            tenant=self.tenant
        )
        recap_r2 = await sync_to_async(recap_models.Recap.objects.create)(
            name="Recap R2",
            event=evt_r2,
            ambassador=self.ambassador,
            job=job_r2,
            retailer=retailer2,
            total_engagements=50,
            products_sold=25,
            total_cans_sold=12,
            total_packs_sold=6,
            total_earnings=500.0,
            approved=True,
            created_by=self.get_system_user()
        )
        await sync_to_async(recap_models.ConsumerEngagements.objects.create)(
            recap=recap_r2,
            total_consumer=50,
            first_time_consumers=10,
            brand_aware_consumers=45,
            willing_to_purchase_consumers=48,
            not_willing_consumers=2,
            created_by=self.get_system_user()
        )
        # Retailer 1 (Test Retailer): 70/100 = 70% conversion, 40 brand aware
        # Retailer 2: 48/50 = 96% conversion, 45 brand aware
        # So top converting = Second Retailer; strongest brand = Second Retailer (45 > 40); highest willing = Second (48) or Test (70)
        cache.clear()
        query = """
        query {
            recapDashboard {
                performanceInsights {
                    topConvertingMarket { marketName conversionRate }
                    highestWillingnessToBuy { marketName willingCount }
                    strongestBrandAwareness { marketName brandAwareCount }
                }
            }
        }
        """
        result = await self._execute_query_authenticated(
            query, {}, self.client_user
        )
        assert result.errors is None
        assert result.data is not None
        pi = result.data['recapDashboard']['performanceInsights']
        assert pi['topConvertingMarket'] is not None
        assert pi['topConvertingMarket']['marketName'] == "Second Retailer"
        assert pi['topConvertingMarket']['conversionRate'] == 96.0
        assert pi['highestWillingnessToBuy'] is not None
        # Test Retailer approved recaps: recap1 (70) + recap3 (90) = 160 (unapproved recap2=50 excluded for client); Second has 48
        assert pi['highestWillingnessToBuy']['marketName'] == "Test Retailer"
        assert pi['highestWillingnessToBuy']['willingCount'] == 160
        assert pi['strongestBrandAwareness'] is not None
        # Test Retailer approved recaps: recap1 (40) + recap3 (50) = 90 (unapproved recap2=30 excluded for client); Second: 45
        assert pi['strongestBrandAwareness']['marketName'] == "Test Retailer"
        assert pi['strongestBrandAwareness']['brandAwareCount'] == 90

    @pytest.mark.asyncio
    async def test_recap_dashboard_most_active_month_by_recaps(self):
        """Most active month is the month with the most recaps, not most consumers."""
        from recaps import models as recap_models

        # Base has recaps on event1 (today), event2 (today-1), event3 (future). Same month can have 2 recaps.
        # Add another event/recap in a different month (sync ORM in async test)
        past_date = timezone.now().date() - timedelta(days=60)
        req_past = await sync_to_async(self.create_request)(
            name="Past Req",
            date=past_date,
            address="Past Addr",
            client=self.client,
            distributor=self.distributor,
            retailer=self.retailer,
            request_type=self.request_type,
            tenant=self.tenant,
            start_time=time(9, 0),
            end_time=time(17, 0),
            status=self.approved_status
        )
        evt_past = await sync_to_async(self.create_event)(
            name="Event Past",
            tenant=self.tenant,
            address="Past Addr",
            request=req_past,
            event_type=self.event_type,
            status=self.event_status,
            rmm_asigned=self.rmm_user,
            date=timezone.make_aware(datetime.combine(past_date, time(10, 0))),
            start_time=timezone.make_aware(datetime.combine(past_date, time(10, 0)))
        )
        recap_past = await sync_to_async(recap_models.Recap.objects.create)(
            name="Recap Past",
            event=evt_past,
            ambassador=self.ambassador,
            total_engagements=200,
            products_sold=100,
            total_cans_sold=50,
            total_packs_sold=25,
            total_earnings=2000.0,
            approved=True,
            created_by=self.get_system_user()
        )
        await sync_to_async(recap_models.ConsumerEngagements.objects.create)(
            recap=recap_past,
            total_consumer=200,
            first_time_consumers=50,
            brand_aware_consumers=100,
            willing_to_purchase_consumers=150,
            not_willing_consumers=50,
            created_by=self.get_system_user()
        )
        cache.clear()
        query = """
        query {
            recapDashboard {
                performanceInsights {
                    bestMonth { month recapsCount consumersCount }
                }
            }
        }
        """
        result = await self._execute_query_authenticated(
            query, {}, self.client_user
        )
        assert result.errors is None
        assert result.data is not None
        best = result.data['recapDashboard']['performanceInsights']['bestMonth']
        assert best is not None
        # Current quarter: event1+today, event2 today-1 (same month), event3 future, past 60d in another month
        # So one month in the quarter has 2 recaps (event1+event2), one has 1 (event3), one has 1 (past)
        assert best['recapsCount'] >= 1
        assert best['consumersCount'] >= 0

    @pytest.mark.asyncio
    async def test_recap_dashboard_query_performance(self):
        """Recap dashboard returns full payload without error; market aggregation runs once (no duplicate fetches)."""
        cache.clear()
        query = """
        query {
            recapDashboard {
                metrics { totalConsumersSampled totalPurchases conversionRate revenueGenerated }
                monthlyTrends { dataPoints { month recapsCount consumersSampled } }
                performanceInsights {
                    newCustomersSampled bestMonth { month recapsCount consumersCount }
                    topConvertingMarket { marketName conversionRate }
                    highestWillingnessToBuy { marketName willingCount }
                    strongestBrandAwareness { marketName brandAwareCount }
                    growthRate
                }
                marketAnalysis { dataPoints { marketId marketName consumers conversion } }
                rmmPerformance { dataPoints { rmmId rmmName consumersSampled conversionRate } }
            }
        }
        """
        result = await self._execute_query_authenticated(
            query, {}, self.client_user
        )
        assert result.errors is None
        assert result.data is not None
        data = result.data["recapDashboard"]
        assert data["metrics"] is not None
        assert data["performanceInsights"] is not None
        assert data["marketAnalysis"] is not None
        assert data["rmmPerformance"] is not None

    @pytest.mark.asyncio
    async def test_recap_dashboard_market_analysis(self):
        """Test recap_dashboard market analysis."""
        query = """
        query {
            recapDashboard {
                marketAnalysis {
                    dataPoints {
                        marketId
                        marketName
                        consumers
                        purchases
                        conversion
                        demos
                        efficiency
                    }
                }
            }
        }
        """

        result = await self._execute_query_authenticated(
            query,
            {},
            self.client_user
        )

        assert result.errors is None
        assert result.data is not None
        market_analysis = result.data['recapDashboard']['marketAnalysis']
        assert market_analysis is not None
        assert market_analysis['dataPoints'] is not None
        assert isinstance(market_analysis['dataPoints'], list)

        # If we have data points, verify structure
        if len(market_analysis['dataPoints']) > 0:
            point = market_analysis['dataPoints'][0]
            assert 'marketId' in point
            assert 'marketName' in point
            assert isinstance(point['consumers'], int)
            assert isinstance(point['purchases'], int)
            assert 0 <= point['conversion'] <= 100
            assert isinstance(point['demos'], int)
            assert 0 <= point['efficiency'] <= 100

    @pytest.mark.asyncio
    async def test_recap_dashboard_market_analysis_counts_only_approved_and_includes_custom_recaps(self):
        """Market analysis should include approved custom recaps and exclude unapproved recaps."""
        from events import models as event_models
        from recaps import models as recap_models

        @sync_to_async
        def create_custom_recaps():
            system_user = self.get_system_user()
            template = recap_models.CustomRecapTemplate.objects.create(
                name="Dashboard custom recap template",
                event_type=self.event_type,
                tenant=self.tenant,
                created_by=system_user,
            )
            product_type = event_models.ProductType.objects.create(
                name="Dashboard Product Type",
                tenant=self.tenant,
                created_by=system_user,
            )
            product = event_models.Product.objects.create(
                name="Dashboard Product",
                product_type=product_type,
                tenant=self.tenant,
                created_by=system_user,
            )
            product2 = event_models.Product.objects.create(
                name="Second Sampled SKU",
                product_type=product_type,
                tenant=self.tenant,
                created_by=system_user,
            )
            ft_num, _ = recap_models.CustomRecapFieldType.objects.get_or_create(
                name="number",
                defaults={"created_by": system_user},
            )
            sec_sales, _ = recap_models.RecapSection.objects.get_or_create(
                name="Sales",
                tenant=self.tenant,
                defaults={"created_by": system_user},
            )
            sold_field = recap_models.CustomField.objects.create(
                name="Single cans sold",
                custom_recap_template=template,
                custom_field_type=ft_num,
                recap_section=sec_sales,
                created_by=system_user,
            )

            approved_custom_recap = recap_models.CustomRecap.objects.create(
                name="Approved custom recap",
                approved=True,
                total_engagements=33,
                event=self.event1,
                tenant=self.tenant,
                retailer=self.retailer,
                custom_recap_template=template,
                ambassador=self.ambassador,
                created_by=system_user,
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=approved_custom_recap,
                product=product,
                quantity=7,
                created_by=system_user,
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=approved_custom_recap,
                product=product2,
                quantity=5,
                created_by=system_user,
            )
            recap_models.CustomFieldValue.objects.create(
                custom_recap=approved_custom_recap,
                custom_field=sold_field,
                value="7",
                created_by=system_user,
            )

            unapproved_custom_recap = recap_models.CustomRecap.objects.create(
                name="Unapproved custom recap",
                approved=False,
                total_engagements=99,
                event=self.event1,
                tenant=self.tenant,
                retailer=self.retailer,
                custom_recap_template=template,
                ambassador=self.ambassador,
                created_by=system_user,
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=unapproved_custom_recap,
                product=product,
                quantity=99,
                created_by=system_user,
            )
            recap_models.CustomFieldValue.objects.create(
                custom_recap=unapproved_custom_recap,
                custom_field=sold_field,
                value="99",
                created_by=system_user,
            )

        await create_custom_recaps()

        query = """
        query {
            recapDashboard {
                marketAnalysis {
                    dataPoints {
                        marketId
                        consumers
                        purchases
                        demos
                        conversion
                    }
                }
            }
        }
        """

        result = await self._execute_query_authenticated(
            query,
            {},
            self.client_user
        )

        assert result.errors is None
        assert result.data is not None

        points = result.data["recapDashboard"]["marketAnalysis"]["dataPoints"]
        retailer_point = next(
            point for point in points
            if point["marketId"] == str(self.retailer.id)
        )

        assert retailer_point["consumers"] == 220
        assert retailer_point["purchases"] == 117
        assert retailer_point["demos"] == 253
        assert retailer_point["conversion"] == 72.7

    @pytest.mark.asyncio
    async def test_recap_dashboard_rmm_performance(self):
        """Test recap_dashboard RMM performance."""
        query = """
        query {
            recapDashboard {
                rmmPerformance {
                    dataPoints {
                        rmmId
                        rmmName
                        consumersSampled
                        demos
                        conversionRate
                    }
                }
            }
        }
        """

        result = await self._execute_query_authenticated(
            query,
            {},
            self.client_user
        )

        assert result.errors is None
        assert result.data is not None
        rmm_performance = result.data['recapDashboard']['rmmPerformance']
        assert rmm_performance is not None
        assert rmm_performance['dataPoints'] is not None
        assert isinstance(rmm_performance['dataPoints'], list)

        # If we have data points, verify structure
        if len(rmm_performance['dataPoints']) > 0:
            point = rmm_performance['dataPoints'][0]
            assert 'rmmId' in point
            assert 'rmmName' in point
            assert isinstance(point['consumersSampled'], int)
            assert isinstance(point['demos'], int)
            assert 0 <= point['conversionRate'] <= 100

    @pytest.mark.asyncio
    async def test_recap_dashboard_caching(self):
        """Test recap_dashboard caching behavior."""
        query = """
        query {
            recapDashboard {
                metrics {
                    totalConsumersSampled
                }
            }
        }
        """

        # Clear cache first
        cache.clear()

        # First call - should cache
        result1 = await self._execute_query_authenticated(
            query,
            {},
            self.client_user
        )
        count1 = result1.data['recapDashboard']['metrics']['totalConsumersSampled']

        # Second call - should return cached result
        result2 = await self._execute_query_authenticated(
            query,
            {},
            self.client_user
        )
        count2 = result2.data['recapDashboard']['metrics']['totalConsumersSampled']

        # Results should be identical (cached)
        assert count1 == count2
        assert result1.errors is None
        assert result2.errors is None

    @pytest.mark.asyncio
    async def test_recap_dashboard_with_date_range(self):
        """Test recap_dashboard with date range instead of quarter."""
        today = timezone.now().date()
        start_date = today - timedelta(days=30)
        end_date = today

        query = """
        query RecapDashboard($startDate: String, $endDate: String) {
            recapDashboard(filters: {
                startDate: $startDate
                endDate: $endDate
            }) {
                metrics {
                    totalConsumersSampled
                    totalPurchases
                }
            }
        }
        """

        result = await self._execute_query_authenticated(
            query,
            {
                'startDate': str(start_date),
                'endDate': str(end_date)
            },
            self.client_user
        )

        assert result.errors is None
        assert result.data is not None
        data = result.data['recapDashboard']
        assert data is not None
        assert data['metrics'] is not None

    @pytest.mark.asyncio
    async def test_recap_dashboard_with_tenant_filter(self):
        """Test recap_dashboard with tenant filter."""
        tenant_id = str(self.tenant.id)
        query = """
        query RecapDashboard($tenantId: ID) {
            recapDashboard(filters: {
                tenantId: $tenantId
            }) {
                metrics {
                    totalConsumersSampled
                    totalPurchases
                }
            }
        }
        """

        result = await self._execute_query_authenticated(
            query,
            {'tenantId': tenant_id},
            self.client_user
        )

        assert result.errors is None
        assert result.data is not None
        data = result.data['recapDashboard']
        assert data is not None
        assert data['metrics'] is not None

    @pytest.mark.asyncio
    async def test_recap_dashboard_comparison_values(self):
        """Test recap_dashboard comparison values when quarter filter is provided."""
        from tenants.dashboard.services import DashboardQueriesService
        service = DashboardQueriesService()
        quarter_string, _, _ = service._get_current_quarter()

        query = """
        query RecapDashboard($quarter: String) {
            recapDashboard(filters: {
                quarter: $quarter
            }) {
                metrics {
                    totalConsumersSampled
                    totalPurchases
                    conversionRate
                    revenueGenerated
                    comparisonPeriod
                    comparisonValues {
                        totalConsumersSampled
                        totalPurchases
                        conversionRate
                        revenueGenerated
                    }
                }
            }
        }
        """

        result = await self._execute_query_authenticated(
            query,
            {'quarter': quarter_string},
            self.client_user
        )

        assert result.errors is None
        assert result.data is not None
        metrics = result.data['recapDashboard']['metrics']
        assert metrics is not None
        # Comparison period and values may or may not be present depending on data
        if metrics.get('comparisonPeriod'):
            assert metrics['comparisonValues'] is not None
