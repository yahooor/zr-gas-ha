"""The 中燃在线 (ZR Gas) integration for Home Assistant.

This integration monitors gas account balance and usage through the
ZR Gas (中燃在线) cloud API. It supports two data sources of the same
backend (在线端 mp / 缴费端 pay, see ``api.py``), normalizes their
different field mappings into one coordinator/sensor model, and creates
sensor entities for each bound gas customer account.

Setup flow:
  1. User picks a data source and authenticates
     (在线端: SMS login or token import; 缴费端: token import only)
  2. Integration discovers bound gas customer accounts
  3. For each account, a DataUpdateCoordinator is created
  4. Sensor platform is forwarded for entity creation
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import aiohttp
import homeassistant.util.dt as dt_util
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .api import (
    ZrGasApiError,
    ZrGasAuthError,
    ZrGasBaseApi,
    ZrGasBillsUnavailable,
    ZrGasMpApi,
    ZrGasPayApi,
    miniapp_label,
)
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_BILL_YEARS,
    CONF_CUSTOMERS,
    CONF_METER_VOLUME_THRESHOLD,
    CONF_SOURCE,
    CONF_TIER_1_PRICE,
    CONF_TIER_2_PRICE,
    CONF_TIER_2_START,
    CONF_TIER_3_PRICE,
    CONF_TIER_3_START,
    CONF_TIER_CYCLE_START,
    CONF_UPDATE_INTERVAL,
    CONF_USER_ID,
    CONF_X_MAS_APP_INFO,
    DEFAULT_BILL_YEARS,
    DEFAULT_METER_VOLUME_THRESHOLD,
    DEFAULT_TIER_1_PRICE,
    DEFAULT_TIER_2_PRICE,
    DEFAULT_TIER_2_START,
    DEFAULT_TIER_3_PRICE,
    DEFAULT_TIER_3_START,
    DEFAULT_TIER_CYCLE_START,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    SOURCE_MP,
    SOURCE_PAY,
)
from .models import (
    MonthlyStat,
    TierConfig,
    YearlyStat,
    ZrGasBill,
    ZrGasBillHistory,
    ZrGasDeviceData,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR, Platform.BUTTON]


def build_api_client(
    session, source: str, access_token: str, user_id: str, x_mas_app_info: str = ""
) -> ZrGasBaseApi:
    """Create the source-specific API client.

    Args:
        session: aiohttp client session.
        source: Data source (SOURCE_MP / SOURCE_PAY).
        access_token: Access token from login/import.
        user_id: User identifier.
        x_mas_app_info: x-mas-app-info header (online source only).

    Returns:
        A ZrGasBaseApi subclass instance for the requested source.
    """
    if source == SOURCE_PAY:
        return ZrGasPayApi(
            session,
            access_token=access_token,
            user_id=user_id,
        )
    # 在线端（默认，兼容旧版无 source 字段的配置条目）
    return ZrGasMpApi(
        session,
        access_token=access_token,
        user_id=user_id,
        x_mas_app_info=x_mas_app_info,
    )


def _build_tier_config(options: dict[str, Any]) -> TierConfig:
    """从 Options 构建 TierConfig 实例。"""
    return TierConfig(
        tier_2_start=float(options.get(CONF_TIER_2_START, DEFAULT_TIER_2_START)),
        tier_3_start=float(options.get(CONF_TIER_3_START, DEFAULT_TIER_3_START)),
        tier_1_price=float(options.get(CONF_TIER_1_PRICE, DEFAULT_TIER_1_PRICE)),
        tier_2_price=float(options.get(CONF_TIER_2_PRICE, DEFAULT_TIER_2_PRICE)),
        tier_3_price=float(options.get(CONF_TIER_3_PRICE, DEFAULT_TIER_3_PRICE)),
        tier_cycle_start_md=options.get(CONF_TIER_CYCLE_START, DEFAULT_TIER_CYCLE_START),
    )


def _calculate_monthly_stats(bills: list[ZrGasBill]) -> list[MonthlyStat]:
    """从账单列表计算自然月统计。

    将同月的账单汇总为一条 MonthlyStat。
    API 返回的 period 格式为 YYYYMM。
    """
    month_map: dict[str, MonthlyStat] = {}
    for bill in bills:
        period = bill.period
        if not (
            isinstance(period, str)
            and len(period) == 6
            and period.isascii()
            and period.isdigit()
            and "01" <= period[4:] <= "12"
        ):
            continue
        # 格式化为 YYYY-MM
        month_key = f"{bill.period[:4]}-{bill.period[4:6]}"
        if month_key not in month_map:
            month_map[month_key] = MonthlyStat(month=month_key, gas_num=0.0, gas_cost=0.0)
        month_map[month_key].gas_num += bill.usage_volume
        month_map[month_key].gas_cost += bill.usage_amount

    return sorted(month_map.values(), key=lambda m: m.month)


def _calculate_yearly_stats(monthly_stats: list[MonthlyStat]) -> list[YearlyStat]:
    """从月度统计汇总年度统计。"""
    year_map: dict[str, YearlyStat] = {}
    for ms in monthly_stats:
        year_key = ms.month[:4]
        if year_key not in year_map:
            year_map[year_key] = YearlyStat(year=year_key, gas_num=0.0, gas_cost=0.0)
        year_map[year_key].gas_num += ms.gas_num
        year_map[year_key].gas_cost += ms.gas_cost

    return sorted(year_map.values(), key=lambda y: y.year)


def _calculate_tier_cycle_start(tier_cycle_start_md: str) -> str:
    """根据阶梯周期起始月日计算当前周期的起始日期。

    例如 tier_cycle_start_md="01-01" → 当前周期从今年1月1日起
    例如 tier_cycle_start_md="12-31" → 当前周期从去年12月31日起
    """
    now = dt_util.now()
    try:
        sm = int(tier_cycle_start_md[:2])
        sd = int(tier_cycle_start_md[3:5])
    except (ValueError, IndexError):
        sm, sd = 1, 1

    # 构建今年的周期起始日
    try:
        md_this_year = datetime(now.year, sm, sd, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    except ValueError:
        md_this_year = datetime(now.year, 1, 1, tzinfo=dt_util.DEFAULT_TIME_ZONE)

    if now >= md_this_year:
        return md_this_year.strftime("%Y-%m-%d")
    return datetime(now.year - 1, sm, sd, tzinfo=dt_util.DEFAULT_TIME_ZONE).strftime("%Y-%m-%d")


@dataclass
class AnnualSummary:
    """当前阶梯周期的累计汇总。"""

    usage: float  # 累计用气量 (m³)
    cost: float  # 累计费用 (CNY)
    tier: int  # 当前档位 1/2/3
    tier_price: float  # 当前档位单价 (CNY/m³)
    cycle_start: str  # 周期起始日 YYYY-MM-DD
    remaining: float  # 当前档位剩余额度 (m³，第三档为 inf)


def _calculate_annual_usage(
    monthly_stats: list[MonthlyStat],
    tier_config: TierConfig,
) -> AnnualSummary:
    """计算当前阶梯周期的累计用气量与费用。

    从阶梯周期起始月份开始累加月度用量与费用。
    """
    cycle_start = _calculate_tier_cycle_start(tier_config.tier_cycle_start_md)
    cycle_year = int(cycle_start[:4])
    cycle_month = int(cycle_start[5:7])

    annual_usage = 0.0
    annual_cost = 0.0
    for ms in monthly_stats:
        try:
            ms_year = int(ms.month[:4])
            ms_month = int(ms.month[5:7])
        except (ValueError, IndexError):
            continue
        # 判断是否在当前阶梯周期内
        ms_val = ms_year * 12 + ms_month
        cycle_val = cycle_year * 12 + cycle_month
        if ms_val >= cycle_val:
            annual_usage += ms.gas_num
            annual_cost += ms.gas_cost

    tier_num, tier_price, remaining = tier_config.get_tier_info(annual_usage)
    return AnnualSummary(
        usage=annual_usage,
        cost=annual_cost,
        tier=tier_num,
        tier_price=tier_price,
        cycle_start=cycle_start,
        remaining=remaining,
    )


def _pick_bills(
    bill_list: list[ZrGasBill], current_period: str
) -> tuple[ZrGasBill | None, ZrGasBill | None]:
    """Select the latest and preceding billed periods, summing split bills."""
    by_period: dict[str, list[ZrGasBill]] = {}
    for bill in bill_list:
        p = bill.period
        if (
            p
            and len(p) == 6
            and p.isascii()
            and p.isdigit()
            and "01" <= p[4:] <= "12"
            and p <= current_period
        ):
            by_period.setdefault(p, []).append(bill)

    def aggregate(period: str) -> ZrGasBill:
        rows = by_period[period]
        prices = {b.unit_price for b in rows}
        return ZrGasBill(
            period=period,
            usage_volume=sum(b.usage_volume for b in rows),
            usage_amount=sum(b.usage_amount for b in rows),
            unit_price=prices.pop() if len(prices) == 1 else None,
        )

    periods = sorted(by_period, reverse=True)[:2]
    return (
        aggregate(periods[0]) if periods else None,
        aggregate(periods[1]) if len(periods) == 2 else None,
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up 中燃在线 from a config entry.

    Creates a source-specific API client using HA's shared aiohttp
    session, initializes coordinators for each bound gas account, and
    forwards setup to the sensor platform.
    """
    hass.data.setdefault(DOMAIN, {})

    source = entry.data.get(CONF_SOURCE, SOURCE_MP)
    access_token = entry.data[CONF_ACCESS_TOKEN]
    user_id = entry.data.get(CONF_USER_ID, "")
    x_mas_app_info = entry.data.get(CONF_X_MAS_APP_INFO, "")
    customers = entry.data.get(CONF_CUSTOMERS, [])
    update_interval_seconds = entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
    tier_config = _build_tier_config(entry.options)
    bill_years = entry.options.get(CONF_BILL_YEARS, DEFAULT_BILL_YEARS)
    meter_volume_threshold = entry.options.get(
        CONF_METER_VOLUME_THRESHOLD, DEFAULT_METER_VOLUME_THRESHOLD
    )

    # Use HA's shared aiohttp session (avoids resource leaks)
    session = async_get_clientsession(hass)

    # Create source-specific API client
    api = build_api_client(session, source, access_token, user_id, x_mas_app_info)

    # Create a coordinator for each customer account
    coordinators: dict[str, ZrGasDataUpdateCoordinator] = {}

    for customer in customers:
        cust_code = customer.get("cust_code", "")
        cust_name = customer.get("cust_name", "")
        ir.async_delete_issue(hass, DOMAIN, f"balance_low_{cust_code}")

        coordinator = ZrGasDataUpdateCoordinator(
            hass=hass,
            api=api,
            source=source,
            cust_code=cust_code,
            cust_name=cust_name,
            update_interval_seconds=update_interval_seconds,
            tier_config=tier_config,
            bill_years=bill_years,
            meter_volume_threshold=meter_volume_threshold,
        )

        # First refresh with error tolerance
        try:
            await coordinator.async_config_entry_first_refresh()
        except (UpdateFailed, ConfigEntryAuthFailed):
            _LOGGER.warning(
                "Initial data fetch failed for %s, will retry on schedule",
                cust_code,
            )
            # Don't fail setup — coordinator will retry on its schedule

        coordinators[cust_code] = coordinator

    # Store coordinators in hass.data (session is managed by HA)
    hass.data[DOMAIN][entry.entry_id] = {
        "api": api,
        "source": source,
        "coordinators": coordinators,
    }

    # Forward to sensor platform
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Register options update listener
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a 中燃在线 config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)

    return unload_ok


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate old config entries to the current version.

    v1 (单数据源) → v2 (双数据源): 补充 source 字段，默认在线端 (mp)，
    其余数据/选项不变。实体 unique_id 对在线端保持不变，升级不换实体。
    """
    if entry.version > 2:
        # 无法降级
        return False

    if entry.version < 2:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_SOURCE: entry.data.get(CONF_SOURCE, SOURCE_MP)},
            version=2,
        )
        _LOGGER.info("Migrated config entry to v2 (source=%s)", entry.data.get(CONF_SOURCE))

    return True


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload a config entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)


class ZrGasDataUpdateCoordinator(DataUpdateCoordinator[ZrGasDeviceData]):
    """Coordinator to fetch and manage data for a single gas customer account.

    Works with either data source (在线端/缴费端): the API client
    normalizes field mappings, the coordinator additionally enriches
    with meter info when the source provides it (缴费端 only).

    Features:
    - Parallel data fetching with asyncio.gather
    - Best-effort meter info enrichment (failure downgrades gracefully)
    - Proper auth error handling for reauth flow
    - Tiered gas pricing calculation
    - Monthly/yearly statistics aggregation
    """

    def __init__(
        self,
        hass: HomeAssistant,
        api: ZrGasBaseApi,
        source: str,
        cust_code: str,
        cust_name: str,
        update_interval_seconds: int,
        tier_config: TierConfig,
        bill_years: int = DEFAULT_BILL_YEARS,
        meter_volume_threshold: float = DEFAULT_METER_VOLUME_THRESHOLD,
    ) -> None:
        """Initialize the coordinator.

        Args:
            hass: Home Assistant instance.
            api: Source-specific API client.
            source: Data source (SOURCE_MP / SOURCE_PAY).
            cust_code: Customer code.
            cust_name: Customer name.
            update_interval_seconds: Refresh interval in seconds.
            tier_config: Tiered gas pricing configuration.
            bill_years: Number of years to query bills.
            meter_volume_threshold: In-meter gas volume alert threshold in m³.
        """
        super().__init__(
            hass,
            logger=_LOGGER,
            name=f"ZR Gas {cust_name} ({cust_code})",
            update_interval=timedelta(seconds=update_interval_seconds),
        )
        self._api = api
        self.source = source
        self.cust_code = cust_code
        self.cust_name = cust_name
        self.tier_config = tier_config
        self.bill_years = bill_years
        self.meter_volume_threshold = meter_volume_threshold
        # v2.2.4: 账单降级告警降频（同一 coordinator 只 WARNING 一次）
        self._bills_degraded_warned = False

    async def _async_update_data(self) -> ZrGasDeviceData:
        """Fetch data from the ZR Gas API (source-agnostic).

        Uses asyncio.gather for parallel data fetching: customer detail,
        bills, and (for 缴费端) meter info. Meter failures downgrade to
        empty enrichment; bill failures downgrade to an empty list.

        Raises:
            ConfigEntryAuthFailed: If the access token has expired.
            UpdateFailed: If the API call fails for other reasons.
        """
        try:
            now = dt_util.now()
            current_period = now.strftime("%Y%m")
            # 可配置的账单查询范围
            start_year = now.year - self.bill_years
            start_period = f"{start_year}{now.strftime('%m')}"

            detail_task = self._api.get_cust_info(self.cust_code, self.cust_name)
            bills_task = self._api.get_customer_money_list(
                self.cust_code, start_period, current_period
            )
            meter_task = self._api.get_meter_info(self.cust_code)
            payment_task = self._api.get_payment_log(self.cust_code)

            detail, bills, meter, payments = await asyncio.gather(
                detail_task,
                bills_task,
                meter_task,
                payment_task,
                return_exceptions=True,
            )

            # Handle exceptions from parallel tasks
            if isinstance(detail, ZrGasAuthError):
                raise ConfigEntryAuthFailed(
                    f"Authentication failed for {self.cust_name}: {detail}"
                ) from detail
            if isinstance(detail, Exception):
                raise UpdateFailed(
                    f"Error fetching detail for {self.cust_name}: {detail}"
                ) from detail
            if isinstance(bills, ZrGasAuthError):
                raise ConfigEntryAuthFailed(
                    f"Authentication failed for {self.cust_name}: {bills}"
                ) from bills
            bill_missing_years = (
                tuple(sorted(bills.missing_years)) if isinstance(bills, ZrGasBillHistory) else ()
            )
            bills_degraded = bool(bill_missing_years)
            if isinstance(bills, ZrGasBillsUnavailable):
                # 账单接口不可用（典型：账号绑定失效）。与"真的没有账单"区分：
                # 账单派生字段一律降级为 unavailable，避免 0.0 被误读为"没花钱"（v2.2.3）
                #
                # v2.2.4: 绑定失效是持久状态、不会自愈，重复 WARNING 只会淹没日志。
                # 首次给出完整指引（含具体小程序渠道），之后降为 DEBUG。
                # 日志同时指明渠道来源，避免用户不知道该去微信还是支付宝小程序。
                if self._bills_degraded_warned:
                    _LOGGER.debug(
                        "账单数据仍处于降级状态（%s），请到%s重新绑定燃气户",
                        bills,
                        miniapp_label(self.source),
                    )
                else:
                    self._bills_degraded_warned = True
                    _LOGGER.warning(
                        "Bills unavailable for %s (%s); bill-derived sensors will report "
                        "unavailable instead of 0 — 请到%s重新绑定燃气户",
                        self.cust_name,
                        bills,
                        miniapp_label(self.source),
                    )
                bills_degraded = True
                bills = []
            elif isinstance(bills, Exception):
                _LOGGER.warning(
                    "Failed to fetch bills for %s from %s: %s",
                    self.cust_name,
                    miniapp_label(self.source),
                    bills,
                )
                bills = []
                bills_degraded = True
            try:
                meter_snapshot = await self._api.get_meter_snapshot(detail)
            except (ZrGasApiError, aiohttp.ClientError, TimeoutError, ValueError) as err:
                # Optional query: never substitute the unrelated CRM fields or log its response.
                _LOGGER.debug("Meter snapshot unavailable (%s)", type(err).__name__)
                meter_snapshot = None
            if isinstance(meter, Exception):
                # Meter enrichment is best-effort
                _LOGGER.debug(
                    "Meter info unavailable for %s (%s): %s",
                    self.cust_name,
                    miniapp_label(self.source),
                    meter,
                )
                meter = None
            if isinstance(payments, Exception):
                # Payment log is best-effort (借鉴 hazr 端点，失败静默降级)
                _LOGGER.debug(
                    "Payment log unavailable for %s (%s): %s",
                    self.cust_name,
                    miniapp_label(self.source),
                    payments,
                )
                payments = []
            payment_list = payments if isinstance(payments, list) else []
            last_payment = payment_list[0] if payment_list else None

            # Find the most recent bill + previous bill for monthly usage/cost
            monthly_usage = None
            monthly_cost = None
            period = ""
            unit_price = None
            last_month_usage = None
            last_month_cost = None
            last_bill_period = ""

            bill_list: list[ZrGasBill] = (
                [bill for bill in bills if bill.period <= current_period]
                if isinstance(bills, list)
                else []
            )
            if bill_list:
                matched_bill, prev_bill = _pick_bills(bill_list, current_period)
                if matched_bill is not None:
                    monthly_usage = matched_bill.usage_volume
                    monthly_cost = matched_bill.usage_amount
                    if matched_bill.period:
                        period = matched_bill.period
                    unit_price = matched_bill.unit_price
                if prev_bill is not None:
                    last_month_usage = prev_bill.usage_volume
                    last_month_cost = prev_bill.usage_amount
                    last_bill_period = prev_bill.period

            # ── 统计计算 ──────────────────────────────────────
            monthly_stats = _calculate_monthly_stats(bill_list)
            yearly_stats = _calculate_yearly_stats(monthly_stats)

            # ── 阶梯气价计算 ──────────────────────────────────
            summary = _calculate_annual_usage(monthly_stats, self.tier_config)
            annual_usage = summary.usage
            annual_cost = summary.cost
            current_tier = summary.tier
            current_tier_price = summary.tier_price
            tier_cycle_start = summary.cycle_start
            tier_remaining = summary.remaining

            # 单价: 来源字段优先（缴费端 price / 当月账单单价），
            # 均缺失时从最近账单派生（实付/用量，预付费账户服务端不给单价）
            gas_price = detail.gas_price
            if gas_price is None and not bills_degraded:
                gas_price = unit_price
            price_source = "api" if gas_price is not None else ""
            if not bills_degraded and gas_price is None and monthly_usage and monthly_cost:
                if monthly_usage > 0 and monthly_cost > 0:
                    gas_price = round(monthly_cost / monthly_usage, 3)
                    price_source = "derived"

            data = ZrGasDeviceData(
                source=self.source,
                balance=detail.balance,
                cust_code=detail.cust_code,
                cust_name=detail.cust_name,
                cust_address=detail.cust_address,
                monthly_usage=monthly_usage,
                monthly_cost=monthly_cost,
                period=period,
                unit_price=unit_price,
                owe_money=detail.owe_money,
                new_owe_money=detail.new_owe_money,
                award_money=detail.award_money,
                gas_price=gas_price,
                max_gas=detail.max_gas,
                cust_type=detail.cust_type,
                last_record=detail.last_record,
                meter_snapshot=meter_snapshot,
                purch_times=detail.purch_times,
                last_record_time=detail.last_record_time,
                meter_no=detail.meter_no,
                meter_form_name=detail.meter_form_name,
                card_no=detail.card_no,
                comp_name=detail.comp_name,
                cust_status=detail.cust_status,
                fee=detail.fee,
                card_type=meter.card_type if meter else "",
                vent_date=meter.vent_date if meter else "",
                bar_code=meter.bar_code if meter else "",
                meter_loc=meter.meter_loc if meter else "",
                last_payment=last_payment.amount if last_payment else None,
                last_payment_time=last_payment.pay_time if last_payment else "",
                payment_history=payment_list,
                last_month_usage=last_month_usage,
                last_month_cost=last_month_cost,
                last_bill_period=last_bill_period,
                annual_cost=annual_cost,
                tier_remaining_inf=tier_remaining == float("inf"),
                annual_usage=annual_usage,
                current_tier=current_tier,
                current_tier_price=current_tier_price,
                tier_cycle_start=tier_cycle_start,
                tier_remaining=tier_remaining,
                price_source=price_source,
                monthly_stats=monthly_stats,
                yearly_stats=yearly_stats,
                bills_degraded=bills_degraded,
                bill_missing_years=bill_missing_years,
            )

        except ConfigEntryAuthFailed:
            # Notify user about expired token via HA repairs/notifications
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                f"token_expired_{self.cust_code}",
                is_fixable=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key="token_expired",
                translation_placeholders={
                    "cust_name": self.cust_name,
                },
            )
            raise
        except UpdateFailed:
            raise
        except ZrGasAuthError as err:
            raise ConfigEntryAuthFailed(
                f"Authentication failed for {self.cust_name}: {err}"
            ) from err
        except ZrGasApiError as err:
            raise UpdateFailed(f"Error fetching data for {self.cust_name}: {err}") from err
        except Exception as err:
            raise UpdateFailed(f"Unexpected error for {self.cust_name}: {err}") from err
        else:
            # Data fetched successfully — clear any previous token-expired issue
            ir.async_delete_issue(self.hass, DOMAIN, f"token_expired_{self.cust_code}")

            # Use the same snapshot as the qty_meter_balance sensor.
            issue_id = f"meter_volume_low_{self.source}_{self.cust_code}"
            if (
                meter_snapshot is not None
                and 0 < self.meter_volume_threshold
                and meter_snapshot.volume < self.meter_volume_threshold
            ):
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="meter_volume_low",
                    translation_placeholders={
                        "cust_name": self.cust_name,
                        "volume": f"{meter_snapshot.volume:.2f}",
                        "threshold": f"{self.meter_volume_threshold:.2f}",
                    },
                )
            else:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)

            _LOGGER.debug(
                "Data updated for %s (source=%s): balance=%s, usage=%s, "
                "cost=%s, annual=%s, tier=%s",
                self.cust_name,
                self.source,
                detail.balance,
                monthly_usage,
                monthly_cost,
                annual_usage,
                current_tier,
            )
            return data
