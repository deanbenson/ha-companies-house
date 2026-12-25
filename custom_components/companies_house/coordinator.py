"""Coordinators: one per dataset, driven by the filing history probe.

The probe coordinator owns the adaptive schedule (spec 6.4) and, on a hit,
asks only the coordinators the filing category implicates to refresh. Every
coordinator seeds from its stored snapshot so a reload or restart costs no
requests while the snapshot is fresh, detects changes against the previous
copy, and hands change events to the company or officer runtime, which
fans them out to the event entities and the bus.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    CompaniesHouseAuthError,
    CompaniesHouseBudgetError,
    CompaniesHouseClient,
    CompaniesHouseConnectionError,
    CompaniesHouseNotFoundError,
    CompaniesHouseRateLimitError,
    Priority,
    RateLimitStatus,
)
from .charges import charge_payload
from .const import (
    CONF_CADENCE_MULTIPLIER,
    CONF_CLOSE_WATCH,
    CONF_COMPANY_NAME,
    CONF_COMPANY_NUMBER,
    CONF_DATASETS,
    CONF_LABEL,
    CONF_OFFICER_ID,
    CONF_OFFICER_IDS,
    DEFAULT_CADENCE_MULTIPLIER,
    DOMAIN,
    EVENT_COMPANIES_HOUSE,
    EVENT_COMPANIES_HOUSE_ALERT,
    FILING_CATEGORY_REFRESH,
    FILING_UNKNOWN_REFRESH,
    FINISHED_STATUSES,
    LOGGER,
    OPTIONAL_DATASETS,
    STATUS_DETAIL_STRIKE_OFF,
    STRIKE_OFF_DISCONTINUED_DESCRIPTIONS,
    STRIKE_OFF_NOTICE_DESCRIPTIONS,
    STRIKE_OFF_SUSPENDED_DESCRIPTIONS,
    SUBENTRY_TYPE_COMPANY,
    SUBENTRY_TYPE_OFFICER,
    Dataset,
    OfficerDataset,
    Tier,
)
from .digest import describe_change, logo_for
from .gazette import StrikeOffCountdown, compute_countdown, strike_off_kind
from .models import (
    AppointmentList,
    Charge,
    ChargeList,
    CompanyProfile,
    DateOfBirth,
    DisqualificationMatch,
    DisqualificationResult,
    FilingHistory,
    FilingHistoryItem,
    Insolvency,
    JsonDict,
    OfficerList,
    PscData,
    RecordCandidate,
    RecordSearch,
    StorableModel,
    Structure,
    officer_id_from_link,
    parse_date,
)
from .repairs import (
    async_clear_rate_limited,
    async_clear_subentry_issue,
    async_raise_rate_limited,
    async_raise_subentry_issue,
)
from .risk import SCORING_VERSION, RiskResult, TrackedPerson, compute_risk
from .scheduler import (
    appointments_next_run,
    compute_tier,
    disqualification_next_run,
    jitter,
    probe_interval,
    profile_interval,
    reconciliation_due,
    records_next_run,
    structure_due,
)
from .store import (
    ChangeStore,
    CompanyState,
    DatasetSnapshot,
    OfficerState,
    remember_change,
)

if TYPE_CHECKING:
    from . import CompaniesHouseRuntimeData

type CompaniesHouseConfigEntry = ConfigEntry[CompaniesHouseRuntimeData]

PROBE_SEED_ITEMS = 25
PROBE_CATCH_UP_MAX = 25
# How many filings the probe's snapshot keeps, newest first, so the register's
# recent history stays available (for the report) without another request.
PROBE_KEEP_ITEMS = 25
ACCOUNT_INTERVAL = timedelta(seconds=60)


def find_strike_off(
    items: Iterable[FilingHistoryItem],
) -> tuple[FilingHistoryItem | None, FilingHistoryItem | None]:
    """Return the newest first Gazette notice kept and the filing that ended it.

    ``items`` are newest first. The second item is the newest suspension or
    discontinuation filing above the notice, which decides whether the notice
    still runs; when no notice is kept at all it is the newest such filing
    among them, so a discontinuation is still seen for what it is.
    """
    ended_by: FilingHistoryItem | None = None
    for item in items:
        if item.description in STRIKE_OFF_NOTICE_DESCRIPTIONS:
            return item, ended_by
        if ended_by is None and (
            item.description in STRIKE_OFF_SUSPENDED_DESCRIPTIONS
            or item.description in STRIKE_OFF_DISCONTINUED_DESCRIPTIONS
        ):
            ended_by = item
    return None, ended_by


def signal_changes(subentry_id: str) -> str:
    """Dispatcher signal carrying change events for a subentry."""
    return f"{DOMAIN}_changes_{subentry_id}"


def signal_tier(subentry_id: str) -> str:
    """Dispatcher signal fired when a company's tier or schedule changes."""
    return f"{DOMAIN}_tier_{subentry_id}"


def signal_settings(subentry_id: str) -> str:
    """Dispatcher signal fired when a company's or person's settings change.

    Sent after the settings dialog (or anything else that rewrites the
    subentry) has been applied to the running company or person, so the
    switches showing those settings can catch up straight away.
    """
    return f"{DOMAIN}_settings_{subentry_id}"


def signal_risk(subentry_id: str) -> str:
    """Dispatcher signal fired when a company's risk rating has been recomputed."""
    return f"{DOMAIN}_risk_{subentry_id}"


def signal_new_company(entry_id: str) -> str:
    """Dispatcher signal fired with a CompanyRuntime when a company is added."""
    return f"{DOMAIN}_new_company_{entry_id}"


def signal_new_officer(entry_id: str) -> str:
    """Dispatcher signal fired with an OfficerRuntime when an officer is added."""
    return f"{DOMAIN}_new_officer_{entry_id}"


@dataclass(frozen=True)
class ChangeEvent:
    """A change detected in the register."""

    kind: str
    event_type: str
    payload: dict[str, Any]


class _Runtime:
    """Shared dispatch and buffering for company and officer runtimes."""

    # The store state this runtime writes its change log into.
    state: CompanyState | OfficerState

    def __init__(
        self,
        hass: HomeAssistant,
        subentry: ConfigSubentry,
        store: ChangeStore,
        *,
        notify_instantly: bool = False,
        in_weekly_report: bool = True,
    ) -> None:
        self.hass = hass
        self.subentry = subentry
        self.store = store
        self.ready = False
        self.notify_instantly = notify_instantly
        self.in_weekly_report = in_weekly_report
        self._buffer: list[ChangeEvent] = []

    def _bus_context(self) -> dict[str, Any]:
        raise NotImplementedError

    def _describe(self, event: ChangeEvent) -> tuple[str, str, str]:
        """Return (title, message, link) for an alert. Subclasses implement."""
        raise NotImplementedError

    def _log_change(self, event: ChangeEvent, *, at: datetime | None = None) -> None:
        """Remember the change for reports, dated ``at`` (default: now)."""
        self.state.changes = remember_change(
            self.state.changes,
            {
                "at": (at or dt_util.utcnow()).isoformat(),
                "kind": event.kind,
                "event_type": event.event_type,
                "payload": event.payload,
            },
        )
        self.store.save()

    @callback
    def record(self, event: ChangeEvent, *, at: datetime) -> None:
        """Keep a change in the log under an earlier date, without announcing it.

        For things that happened long before they were noticed, such as old
        accounts read for the first time: the report then files them under
        the week they really happened, and nobody is alerted to old news.
        """
        self._log_change(event, at=at)

    @callback
    def dispatch(self, event: ChangeEvent) -> None:
        """Fan a change out to the event entities, the bus and the change log.

        Events raised before the platforms are loaded are buffered so a
        change detected during setup still reaches its entity. Companies and
        people with "notify instantly" on also raise an alert event carrying
        a plain-English title, message and link.
        """
        if not self.ready:
            self._buffer.append(event)
            return
        self._log_change(event)
        async_dispatcher_send(
            self.hass, signal_changes(self.subentry.subentry_id), event
        )
        context = {
            **self._bus_context(),
            "kind": event.kind,
            "event_type": event.event_type,
            **event.payload,
        }
        self.hass.bus.async_fire(EVENT_COMPANIES_HOUSE, context)
        if self.notify_instantly:
            title, message, link = self._describe(event)
            self.hass.bus.async_fire(
                EVENT_COMPANIES_HOUSE_ALERT,
                {
                    **context,
                    "title": title,
                    "message": message,
                    "link": link,
                    "logo": self.logo_url,
                },
            )

    @property
    def logo_url(self) -> str:
        """Return a logo for alerts, or empty. Companies with a website have one."""
        return ""

    @callback
    def mark_ready(self) -> None:
        """Release buffered events once entities exist."""
        self.ready = True
        buffered, self._buffer = self._buffer, []
        for event in buffered:
            self.dispatch(event)


class CompaniesHouseCoordinator[DataT: StorableModel](DataUpdateCoordinator[DataT]):
    """Base coordinator with snapshot seeding and adaptive scheduling."""

    model: type[DataT]
    snapshot_key: str
    # Coordinators driven by the probe (officers, PSC, charges, insolvency,
    # structure) never schedule themselves: the probe refreshes them on a
    # filing hit and at the weekly and monthly slots. Only the probe and the
    # profile keep their own timers.
    driven_by_probe = False
    # The base class types ``data`` as never None; it is None until the first
    # successful fetch, and the entities rely on that.
    data: DataT | None  # type: ignore[assignment]

    def __init__(
        self,
        hass: HomeAssistant,
        entry: CompaniesHouseConfigEntry,
        client: CompaniesHouseClient,
        store: ChangeStore,
        snapshots: dict[str, DatasetSnapshot],
        *,
        name: str,
    ) -> None:
        """Initialise without a fixed update interval; scheduling is adaptive."""
        super().__init__(
            hass, LOGGER, config_entry=entry, name=name, update_interval=None
        )
        self.client = client
        self.store = store
        self.snapshots = snapshots
        self.fetched_at: datetime | None = None
        self.next_run: datetime | None = None
        self.last_reason = "not run"
        # When the current run of failed refreshes began; None while healthy.
        self.failing_since: datetime | None = None
        self._first_run = True
        self._force_fetch = False

    # -- scheduling -------------------------------------------------------

    @property
    def multiplier(self) -> float:
        """Return the cadence multiplier from the options."""
        assert self.config_entry is not None
        value = self.config_entry.options.get(
            CONF_CADENCE_MULTIPLIER, DEFAULT_CADENCE_MULTIPLIER
        )
        return float(value)

    def interval(self, now: datetime) -> tuple[timedelta, str]:
        """Return the nominal interval and the reason. Subclasses decide."""
        raise NotImplementedError

    def _delay(self, now: datetime) -> tuple[timedelta, str]:
        """Return the delay until the next run, honouring a retry-after."""
        if self._retry_after is not None:
            delay, self._retry_after = timedelta(seconds=self._retry_after), None
            return delay, "retry after"
        interval, reason = self.interval(now)
        interval = jitter(interval)
        if self.fetched_at is not None:
            return max(self.fetched_at + interval - now, timedelta(minutes=1)), reason
        return interval, reason

    @callback
    def _schedule_refresh(self) -> None:
        """Schedule the next refresh with async_call_later instead of a fixed interval."""
        if self.driven_by_probe or (
            self.config_entry and self.config_entry.pref_disable_polling
        ):
            return
        self._async_unsub_refresh()
        now = dt_util.utcnow()
        delay, reason = self._delay(now)
        self.next_run = now + delay
        LOGGER.debug(
            "Scheduling %s: reason=%s, next run %s (in %s)",
            self.name,
            reason,
            self.next_run.isoformat(timespec="seconds"),
            delay,
        )
        self._unsub_refresh = async_call_later(
            self.hass, delay, self._handle_refresh_interval
        )

    @callback
    def reschedule(self) -> None:
        """Recompute the next run, for example after the tier changed."""
        if self._listeners:
            self._schedule_refresh()

    async def async_refresh_now(self, *, on_demand: bool = True) -> None:
        """Refresh immediately, using the on demand reserve by default."""
        self._force_fetch = True
        self._on_demand = on_demand
        try:
            await self.async_refresh()
        finally:
            self._force_fetch = False
            self._on_demand = False

    _on_demand = False

    # -- fetching ---------------------------------------------------------

    async def _async_setup(self) -> None:
        """Seed from the stored snapshot."""
        self.load_snapshot()

    @callback
    def load_snapshot(self) -> None:
        """Seed ``data`` from the stored snapshot, if there is one."""
        snapshot = self.snapshots.get(self.snapshot_key)
        if snapshot is not None and snapshot.data is not None:
            try:
                self.data = self.model.from_storage(snapshot.data)
            except TypeError, ValueError, KeyError:
                LOGGER.debug("Discarding unreadable %s snapshot", self.name)
                return
            self.fetched_at = snapshot.fetched_at

    def _is_fresh(self, now: datetime) -> bool:
        if self.fetched_at is None:
            return False
        interval, _ = self.interval(now)
        return now - self.fetched_at < interval

    async def _fetch(self, priority: Priority) -> DataT:
        raise NotImplementedError

    def _detect_changes(self, previous: DataT, current: DataT) -> None:
        """Compare two copies and dispatch events. Subclasses implement."""

    def _on_not_found(self) -> None:
        """Handle the resource no longer existing. Subclasses may raise repairs."""

    async def _async_update_data(self) -> DataT:
        now = dt_util.utcnow()
        first, self._first_run = self._first_run, False
        if (
            first
            and not self._force_fetch
            and self.data is not None
            and self._is_fresh(now)
        ):
            self.last_reason = "snapshot fresh"
            return self.data
        priority = (
            Priority.ON_DEMAND
            if self.data is None or self._on_demand
            else Priority.SCHEDULED
        )
        try:
            current = await self._fetch(priority)
        except CompaniesHouseAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from err
        except CompaniesHouseBudgetError as err:
            if self.data is None:
                self.failing_since = self.failing_since or now
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="budget_exhausted",
                    retry_after=err.retry_after,
                ) from err
            self._retry_after = err.retry_after
            self.last_reason = f"deferred ({err.reason})"
            LOGGER.debug("%s deferred: %s", self.name, err)
            return self.data
        except CompaniesHouseRateLimitError as err:
            self.failing_since = self.failing_since or now
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="rate_limited",
                retry_after=err.retry_after,
            ) from err
        except CompaniesHouseNotFoundError as err:
            self.failing_since = self.failing_since or now
            self._on_not_found()
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="not_found"
            ) from err
        except CompaniesHouseConnectionError as err:
            self.failing_since = self.failing_since or now
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"error": str(err)},
            ) from err
        previous = self.data
        self.fetched_at = now
        self.failing_since = None
        self.last_reason = "fetched"
        if previous is not None:
            self._detect_changes(previous, current)
        self.snapshots[self.snapshot_key] = DatasetSnapshot(
            fetched_at=now, data=current.to_storage()
        )
        self.store.save()
        return current


# ---------------------------------------------------------------- companies


class CompanyRuntime(_Runtime):
    """Everything set up for one monitored company."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: CompaniesHouseConfigEntry,
        subentry: ConfigSubentry,
        client: CompaniesHouseClient,
        store: ChangeStore,
        *,
        company_number: str,
        close_watch: bool,
        datasets: set[Dataset],
        label: str = "",
        website: str = "",
        notify_instantly: bool = False,
        in_weekly_report: bool = True,
    ) -> None:
        """Create the coordinators for a company."""
        super().__init__(
            hass,
            subentry,
            store,
            notify_instantly=notify_instantly,
            in_weekly_report=in_weekly_report,
        )
        self.entry = entry
        self.company_number = company_number
        self.close_watch = close_watch
        self.datasets = datasets
        self.label = label
        self.website = website
        self.state: CompanyState = store.company(company_number)
        self.tier = Tier.NORMAL
        self.tier_reason = "not evaluated"
        # The last risk rating; None until the profile has been read.
        self.risk: RiskResult | None = None
        self.probe = ProbeCoordinator(hass, entry, client, store, self)
        self.profile = ProfileCoordinator(hass, entry, client, store, self)
        self.officers = (
            OfficersCoordinator(hass, entry, client, store, self)
            if Dataset.OFFICERS in datasets
            else None
        )
        self.psc = (
            PscCoordinator(hass, entry, client, store, self)
            if Dataset.PSC in datasets
            else None
        )
        self.charges = (
            ChargesCoordinator(hass, entry, client, store, self)
            if Dataset.CHARGES in datasets
            else None
        )
        self.insolvency = (
            InsolvencyCoordinator(hass, entry, client, store, self)
            if Dataset.INSOLVENCY in datasets
            else None
        )
        self.structure = (
            StructureCoordinator(hass, entry, client, store, self)
            if Dataset.STRUCTURE in datasets
            else None
        )
        # Always on, like the profile and the filings. Imported here because
        # the accounts coordinator builds on the classes in this module.
        from .accounts_coordinator import AccountsCoordinator

        self.accounts = AccountsCoordinator(hass, entry, client, store, self)

    @property
    def coordinators(self) -> dict[Dataset, CompaniesHouseCoordinator[Any]]:
        """Return the coordinators that exist for this company."""
        optional = {
            Dataset.OFFICERS: self.officers,
            Dataset.PSC: self.psc,
            Dataset.CHARGES: self.charges,
            Dataset.INSOLVENCY: self.insolvency,
            Dataset.STRUCTURE: self.structure,
        }
        result: dict[Dataset, CompaniesHouseCoordinator[Any]] = {
            Dataset.FILINGS: self.probe,
            Dataset.PROFILE: self.profile,
            Dataset.ACCOUNTS: self.accounts,
        }
        result.update({d: c for d, c in optional.items() if c is not None})
        return result

    @property
    def company_name(self) -> str:
        """Return the current company name, or the number until known."""
        if self.profile.data is not None and self.profile.data.company_name:
            return self.profile.data.company_name
        return self.company_number

    def _bus_context(self) -> dict[str, Any]:
        return {
            "company_number": self.company_number,
            "company_name": self.company_name,
        }

    def _describe(self, event: ChangeEvent) -> tuple[str, str, str]:
        return describe_change(
            event.kind,
            event.event_type,
            event.payload,
            subject=self.company_name,
            number=self.company_number,
        )

    @property
    def logo_url(self) -> str:
        """Return the logo for the company's website, if one is set."""
        return logo_for(self.website)

    async def async_first_refresh(self) -> None:
        """Refresh every coordinator once at setup, tolerating failures.

        Snapshots are loaded first so a fresh one costs no request, and so
        changes since the last run are detected rather than replayed. The
        risk rating is not computed here: it depends on the followed people,
        who may not have started yet, so the entry rates every company once
        all of its subentries are up (see ``recompute_risk``).
        """
        for coordinator in self.coordinators.values():
            coordinator.load_snapshot()
        for coordinator in self.coordinators.values():
            await coordinator.async_refresh()
        self.recompute_tier()

    @callback
    def recompute_tier(self) -> None:
        """Re-evaluate the adaptive tier and reschedule the probe if it changed."""
        decision = compute_tier(
            self.profile.data,
            close_watch=self.close_watch,
            last_filing_date=self.state.newest_filing_date,
            today=dt_util.now().date(),
        )
        changed = decision.tier is not self.tier
        self.tier, self.tier_reason = decision.tier, decision.reason
        if changed:
            LOGGER.debug(
                "%s (%s) tier -> %s: %s",
                self.company_name,
                self.company_number,
                self.tier,
                self.tier_reason,
            )
            self.probe.reschedule()
            self.profile.reschedule()
            async_dispatcher_send(self.hass, signal_tier(self.subentry.subentry_id))

    async def async_refresh_datasets(
        self, datasets: Iterable[Dataset], *, reason: str, on_demand: bool = False
    ) -> None:
        """Refresh a set of datasets now."""
        wanted = [d for d in datasets if d in self.coordinators]
        LOGGER.debug(
            "%s: refreshing %s (%s)",
            self.company_number,
            [d.value for d in wanted],
            reason,
        )
        for dataset in wanted:
            await self.coordinators[dataset].async_refresh_now(on_demand=on_demand)
        if Dataset.PROFILE in wanted:
            self.recompute_tier()

    def _tracked_people(self) -> list[TrackedPerson]:
        """Return the followed people, for the disqualification and connected-party rules."""
        runtime = getattr(self.entry, "runtime_data", None)
        if runtime is None:
            return []
        return [
            TrackedPerson(
                name=officer.officer_name,
                officer_ids=list(officer.officer_ids),
                disqualification=officer.disqualification.data,
                appointments=officer.appointments.data,
            )
            for officer in runtime.officers.values()
        ]

    @callback
    def recompute_risk(self, *, announce: bool = True) -> None:
        """Re-rate the company from the data on hand.

        Called after every refresh that lands once the company is live, and
        once by the entry when every company and person has started, so the
        first rating after a restart already sees the followed people. The
        band is remembered in the store and a ``risk-changed`` event fires
        only when it moves, never for the score alone, never on the first
        rating after setup and never on the first rating under a new scoring
        table: a band the new table reads differently is not news about the
        company, and announcing it for every company at once would drown
        the real changes.
        """
        coverage = {
            dataset.value: coordinator.fetched_at
            for dataset, coordinator in self.coordinators.items()
            if coordinator.data is not None
        }
        result = compute_risk(
            profile=self.profile.data,
            officers=self.officers.data if self.officers else None,
            psc=self.psc.data if self.psc else None,
            charges=self.charges.data if self.charges else None,
            insolvency=self.insolvency.data if self.insolvency else None,
            filings=self.probe.data.items if self.probe.data else (),
            state=self.state,
            coverage=coverage,
            people=self._tracked_people(),
            profile_failing_since=self.profile.failing_since,
            accounts=self.accounts.data,
            today=dt_util.now().date(),
        )
        result = replace(result, computed_at=dt_util.utcnow())
        previous = self.risk
        self.risk = result
        LOGGER.debug(
            "%s (%s) risk %s %d: %s",
            self.company_name,
            self.company_number,
            result.band,
            result.score,
            "; ".join(result.reasons) or "no concerns",
        )
        old_band = self.state.risk_band
        same_table = self.state.risk_version == SCORING_VERSION
        if result.band is not None and (result.band != old_band or not same_table):
            self.state.risk_band = result.band
            self.state.risk_score = result.score
            self.state.risk_version = SCORING_VERSION
            self.store.save()
            if (
                announce
                and old_band is not None
                and same_table
                and result.band != old_band
            ):
                self.dispatch(
                    ChangeEvent(
                        "status",
                        "risk-changed",
                        {
                            "old_band": old_band,
                            "new_band": result.band,
                            "score": result.score,
                            "reasons": list(result.reasons),
                            "reason": result.reason,
                        },
                    )
                )
        elif result.band is not None and result.score != self.state.risk_score:
            self.state.risk_score = result.score
            self.store.save()
        if previous is None or (
            previous.band,
            previous.score,
            previous.reasons,
            previous.info,
        ) != (result.band, result.score, result.reasons, result.info):
            async_dispatcher_send(self.hass, signal_risk(self.subentry.subentry_id))

    @property
    def strike_off_proposed(self) -> bool:
        """Return True from the status detail or a first gazette notice.

        Not once a later filing discontinued the strike-off: the register's
        status detail follows that filing days later, or never.
        """
        profile = self.profile.data
        if profile is not None and profile.company_status in FINISHED_STATUSES:
            return False
        state = self.state
        if state.strike_off_discontinued_on is not None:
            return False
        if (
            profile is not None
            and profile.company_status_detail == STATUS_DETAIL_STRIKE_OFF
        ):
            return True
        return state.strike_off_notice_on is not None

    def strike_off_countdown(
        self, today: date | None = None
    ) -> StrikeOffCountdown | None:
        """Return where a live strike-off stands, or None when none is proposed."""
        if not self.strike_off_proposed:
            return None
        state = self.state
        return compute_countdown(
            kind=state.strike_off_kind,
            notice_on=state.strike_off_notice_on,
            suspended_on=state.strike_off_suspended_on,
            transaction_id=state.strike_off_transaction_id,
            today=today or dt_util.now().date(),
        )

    def strike_off_payload(self) -> dict[str, Any]:
        """Return the countdown fields for a strike-off event.

        The bus event already has a ``kind`` (the change kind), so the
        strike-off's own kind travels as ``strike_off_kind``.
        """
        state = self.state
        countdown = compute_countdown(
            kind=state.strike_off_kind,
            notice_on=state.strike_off_notice_on,
            suspended_on=state.strike_off_suspended_on,
            transaction_id=state.strike_off_transaction_id,
            today=dt_util.now().date(),
        )
        return {
            "strike_off_kind": countdown.kind,
            "notice_on": _iso(countdown.notice_on),
            "suspended_on": _iso(countdown.suspended_on),
            "earliest_on": _iso(countdown.earliest_on),
            "objection_deadline": _iso(countdown.objection_deadline),
            "transaction_id": countdown.transaction_id,
        }

    @callback
    def clear_strike_off(self) -> None:
        """Forget the strike-off once it is dropped or done."""
        state = self.state
        state.strike_off_notice_on = None
        state.strike_off_kind = None
        state.strike_off_suspended_on = None
        state.strike_off_transaction_id = None
        state.strike_off_discontinued_on = None
        state.strike_off_awaiting_notice = False

    @callback
    def record_strike_off_notice(
        self, item: FilingHistoryItem, *, suspended_on: date | None = None
    ) -> None:
        """Remember a first Gazette notice; it restarts the clock."""
        self.clear_strike_off()
        state = self.state
        state.strike_off_notice_on = item.date
        state.strike_off_kind = strike_off_kind(item.description)
        state.strike_off_transaction_id = item.transaction_id
        state.strike_off_suspended_on = suspended_on

    @callback
    def record_strike_off_discontinued(self, item: FilingHistoryItem) -> None:
        """Remember that a filing ended the strike-off, whatever the register says."""
        self.clear_strike_off()
        self.state.strike_off_discontinued_on = item.date or dt_util.now().date()

    def _settle_strike_off_from_filings(
        self, *, announce: dict[str, Any] | None
    ) -> str | None:
        """Settle the strike-off from the filings kept.

        Returns "notice" when a first Gazette notice was recovered (running,
        or suspended by a later suspension filing), "discontinued" when the
        newest strike-off filing kept is a discontinuation, so the notice is
        spent whatever the register's status detail says, and None when the
        filings kept say nothing. Given ``announce`` (the status payload of
        the profile change that asked) a recovered notice is announced with
        its countdown, as the probe would have done had it seen the filing
        arrive.
        """
        history = self.probe.data
        if history is None:
            return None
        notice, ended_by = find_strike_off(history.items)
        if (
            ended_by is not None
            and ended_by.description in STRIKE_OFF_DISCONTINUED_DESCRIPTIONS
        ):
            LOGGER.debug(
                "%s: the strike-off was discontinued on %s",
                self.company_number,
                ended_by.date,
            )
            self.record_strike_off_discontinued(ended_by)
            self.store.save()
            return "discontinued"
        if notice is None:
            return None
        self.record_strike_off_notice(
            notice, suspended_on=ended_by.date if ended_by is not None else None
        )
        LOGGER.debug(
            "%s: recovered the Gazette notice of %s (%s)",
            self.company_number,
            notice.date,
            "suspended" if ended_by is not None else "running",
        )
        self.store.save()
        if announce is not None:
            self.dispatch(
                ChangeEvent(
                    "status",
                    "strike-off-proposed",
                    {
                        **announce,
                        "detail": notice.rendered_description,
                        **self.strike_off_payload(),
                    },
                )
            )
        return "notice"

    def _complete_strike_off_notice(self, items: Iterable[FilingHistoryItem]) -> None:
        """Fill in the kind and filing of a notice known by its date alone.

        Stores written before the filing was kept have only the date.
        """
        state = self.state
        for item in items:
            if (
                item.description in STRIKE_OFF_NOTICE_DESCRIPTIONS
                and item.date == state.strike_off_notice_on
            ):
                state.strike_off_kind = strike_off_kind(item.description)
                state.strike_off_transaction_id = item.transaction_id
                self.store.save()
                return

    @callback
    def reconcile_strike_off(self) -> None:
        """Recover the Gazette notice of a strike-off that began before it was watched.

        The first look at a company remembers its filings without firing
        anything, so a company already under a Gazette notice when added has
        no notice date. When the profile says a strike-off is proposed and no
        notice is known, the filings kept by the probe decide: the newest
        first-notice filing supplies it, unless a later filing ended that
        notice (a suspension keeps the notice and records the suspension, a
        discontinuation means the notice is spent). The register's status
        detail alone is not trusted: it can say "proposal to strike off" a
        year after the last notice was suspended or discontinued.
        """
        profile = self.profile.data
        history = self.probe.data
        if profile is None or history is None:
            return
        state = self.state
        if state.strike_off_notice_on is not None:
            if state.strike_off_transaction_id is None:
                self._complete_strike_off_notice(history.items)
            return
        if (
            profile.company_status_detail != STATUS_DETAIL_STRIKE_OFF
            or state.strike_off_discontinued_on is not None
        ):
            return
        self._settle_strike_off_from_filings(announce=None)

    async def async_confirm_strike_off(self, status: dict[str, Any]) -> None:
        """Announce a strike-off the register reports, once the filings are checked.

        Runs when the status detail flips to "proposal to strike off" before
        the probe has seen a Gazette notice. The filings kept may already
        hold the notice (from the first look at the company), which is then
        announced with its countdown, or a later discontinuation, in which
        case the register is behind and nothing is said. Otherwise the probe
        is refreshed now: the notice is normally filed the same day, and the
        probe announces it with the countdown. Only when no notice can be
        found does the profile announce the proposal on its own, without a
        clock; the notice fills that in quietly when it arrives, so one
        notice is announced once whichever side sees it first.
        """
        state = self.state
        settled = self._settle_strike_off_from_filings(announce=status)
        if settled == "notice":
            return
        if settled is None and state.strike_off_discontinued_on is not None:
            # No strike-off filing among those kept: the register is fresher
            # than the discontinuation remembered.
            self.clear_strike_off()
        await self.probe.async_refresh_now(on_demand=True)
        if (
            state.strike_off_notice_on is not None
            or state.strike_off_discontinued_on is not None
            or not self.strike_off_proposed
        ):
            return
        state.strike_off_awaiting_notice = True
        self.store.save()
        self.dispatch(ChangeEvent("status", "strike-off-proposed", status))

    async def async_shutdown(self) -> None:
        """Stop every coordinator."""
        for coordinator in self.coordinators.values():
            await coordinator.async_shutdown()


class _CompanyCoordinator[DataT: StorableModel](CompaniesHouseCoordinator[DataT]):
    def __init__(
        self,
        hass: HomeAssistant,
        entry: CompaniesHouseConfigEntry,
        client: CompaniesHouseClient,
        store: ChangeStore,
        company: CompanyRuntime,
    ) -> None:
        super().__init__(
            hass,
            entry,
            client,
            store,
            company.state.snapshots,
            name=f"{DOMAIN} {company.company_number} {self.snapshot_key}",
        )
        self.company = company

    @property
    def company_number(self) -> str:
        """Return the company number."""
        return self.company.company_number

    @callback
    def _async_refresh_finished(self) -> None:
        """Re-rate the company once a refresh has landed.

        Every dataset feeds the rating. Refreshes before the first rating are
        skipped: the entry rates once after every company and person has
        started, so a new company is never announced as amber for want of
        data that is still on its way. Anything landing after that first
        rating, ready or not, is rated (events wait in the buffer).
        """
        if self.company.risk is not None:
            self.company.recompute_risk()


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value else None


def _keep_recent(
    newest: list[FilingHistoryItem], known: list[FilingHistoryItem]
) -> list[FilingHistoryItem]:
    """Merge a fresh page in front of the filings already held, newest first."""
    seen = {item.transaction_id for item in newest}
    kept = [item for item in known if item.transaction_id not in seen]
    return (list(newest) + kept)[:PROBE_KEEP_ITEMS]


class ProbeCoordinator(_CompanyCoordinator[FilingHistory]):
    """Probe the filing history and drive the other coordinators."""

    model = FilingHistory
    snapshot_key = Dataset.FILINGS.value

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialise with nothing pending."""
        super().__init__(*args, **kwargs)
        self._pending_refresh: set[Dataset] = set()
        self._pending_reason = "filing"

    def interval(self, now: datetime) -> tuple[timedelta, str]:
        """Adaptive probe interval from the company's tier."""
        interval, when = probe_interval(self.company.tier, now, self.multiplier)
        return interval, f"{self.company.tier.value}, {when}"

    async def _fetch(self, priority: Priority) -> FilingHistory:
        state = self.company.state
        number = self.company_number
        seeding = state.filings_total_count is None
        history = await self.client.get_filing_history(
            number, items_per_page=PROBE_SEED_ITEMS if seeding else 1, priority=priority
        )
        newest = history.items[0] if history.items else None
        known = self.data.items if self.data is not None else []
        now = dt_util.utcnow()
        if seeding:
            # First ever look: remember what is there and fire nothing (8.4).
            state.remember_filings([item.transaction_id for item in history.items])
            state.recent_filings = [
                {
                    "transaction_id": i.transaction_id,
                    "date": i.date.isoformat() if i.date else None,
                    "category": i.category,
                }
                for i in history.items
            ]
            self._record_newest(history, newest)
            state.last_reconciled = now
            state.last_structure = now
            self.last_reason = "seeded"
            return history

        changed = history.total_count != state.filings_total_count or (
            newest is not None and newest.transaction_id != state.newest_transaction_id
        )
        new_items: list[FilingHistoryItem] = []
        candidates = history.items
        if changed:
            delta = history.total_count - (state.filings_total_count or 0)
            if delta > 1:
                page = await self.client.get_filing_history(
                    number,
                    items_per_page=min(delta, PROBE_CATCH_UP_MAX),
                    priority=priority,
                )
                candidates = page.items
            new_items = [
                item
                for item in candidates
                if item.transaction_id not in state.seen_transaction_ids
            ]
            self._record_newest(history, newest)
            state.remember_filings([item.transaction_id for item in candidates])
            for item in reversed(new_items):
                state.recent_filings.insert(
                    0,
                    {
                        "transaction_id": item.transaction_id,
                        "date": item.date.isoformat() if item.date else None,
                        "category": item.category,
                    },
                )
            del state.recent_filings[100:]
            for item in reversed(new_items):  # oldest first
                self._fire_filing(item)
            refresh: set[Dataset] = set()
            for item in new_items:
                refresh.update(
                    FILING_CATEGORY_REFRESH.get(
                        item.category or "", FILING_UNKNOWN_REFRESH
                    )
                )
            if changed and not new_items:
                refresh.add(Dataset.PROFILE)
            self._pending_refresh |= refresh
        if reconciliation_due(number, now, state.last_reconciled):
            # Accounts are read when filed, never re-read on the weekly slot.
            self._pending_refresh |= set(Dataset) - {
                Dataset.FILINGS,
                Dataset.STRUCTURE,
                Dataset.ACCOUNTS,
            }
            self._pending_reason = "weekly reconciliation"
            state.last_reconciled = now
        if structure_due(number, now, state.last_structure):
            self._pending_refresh.add(Dataset.STRUCTURE)
            state.last_structure = now
        return replace(history, items=_keep_recent(candidates, known))

    def _record_newest(
        self, history: FilingHistory, newest: FilingHistoryItem | None
    ) -> None:
        state = self.company.state
        state.filings_total_count = history.total_count
        if newest is not None:
            state.newest_transaction_id = newest.transaction_id
            state.newest_filing_date = newest.date

    def _fire_filing(self, item: FilingHistoryItem) -> None:
        self.company.dispatch(
            ChangeEvent("filing", item.event_type, item.event_payload())
        )
        state = self.company.state
        status = {
            "old_status": None,
            "new_status": None,
            "detail": item.rendered_description,
        }
        if item.description in STRIKE_OFF_NOTICE_DESCRIPTIONS:
            # A fresh notice restarts the clock, even after a suspension. When
            # the profile announced the proposal first (the notice was not yet
            # filed) this fills in the countdown without saying it again.
            announced = state.strike_off_awaiting_notice
            self.company.record_strike_off_notice(item)
            if not announced:
                self.company.dispatch(
                    ChangeEvent(
                        "status",
                        "strike-off-proposed",
                        {**status, **self.company.strike_off_payload()},
                    )
                )
        elif item.description in STRIKE_OFF_SUSPENDED_DESCRIPTIONS:
            state.strike_off_suspended_on = item.date
            self.company.dispatch(
                ChangeEvent(
                    "status",
                    "strike-off-suspended",
                    {**status, **self.company.strike_off_payload()},
                )
            )
        elif item.description in STRIKE_OFF_DISCONTINUED_DESCRIPTIONS:
            # The filing ends the strike-off; the register's status detail
            # follows later, and the profile then has nothing to add. When
            # the profile cleared first, it already said so.
            live = self.company.strike_off_proposed
            self.company.record_strike_off_discontinued(item)
            if live:
                self.company.dispatch(
                    ChangeEvent("status", "strike-off-discontinued", status)
                )

    async def _async_update_data(self) -> FilingHistory:
        self._pending_refresh = set()
        self._pending_reason = "filing"
        return await super()._async_update_data()

    @callback
    def _async_refresh_finished(self) -> None:
        """Start the refreshes the new filings call for, now the data is in place.

        Background tasks start eagerly, so this runs after ``data`` has been
        assigned: the dependent coordinators (and the strike-off back-fill)
        see the new filing history, not the previous one.
        """
        if self.last_update_success and self.data is not None:
            self.company.reconcile_strike_off()
        if self._pending_refresh:
            pending, self._pending_refresh = self._pending_refresh, set()
            assert self.config_entry is not None
            self.config_entry.async_create_background_task(
                self.hass,
                self.company.async_refresh_datasets(
                    sorted(pending), reason=self._pending_reason
                ),
                name=f"{self.name} dispatch",
            )


class ProfileCoordinator(_CompanyCoordinator[CompanyProfile]):
    """The company profile: deadlines, status, name, address."""

    model = CompanyProfile
    snapshot_key = Dataset.PROFILE.value

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialise with no strike-off waiting to be confirmed."""
        super().__init__(*args, **kwargs)
        self._strike_off_flip: dict[str, Any] | None = None

    def interval(self, now: datetime) -> tuple[timedelta, str]:
        """Daily, 6 hourly within 14 days of a deadline, monthly once dissolved."""
        return profile_interval(
            self.data, self.company.tier, dt_util.as_local(now).date(), self.multiplier
        )

    async def _fetch(self, priority: Priority) -> CompanyProfile:
        return await self.client.get_company(self.company_number, priority=priority)

    def _on_not_found(self) -> None:
        self.company.state.not_found = True
        async_raise_subentry_issue(
            self.hass,
            key="company_not_found",
            entry_id=self.company.entry.entry_id,
            subentry_id=self.company.subentry.subentry_id,
            placeholders={
                "number": self.company_number,
                "company": self.company.company_name,
            },
        )

    def _detect_changes(
        self, previous: CompanyProfile, current: CompanyProfile
    ) -> None:
        dispatch = self.company.dispatch
        if previous.company_status != current.company_status:
            payload = {
                "old_status": previous.company_status,
                "new_status": current.company_status,
                "detail": current.company_status_detail,
            }
            dispatch(ChangeEvent("status", "status-changed", payload))
            if current.company_status in FINISHED_STATUSES:
                dispatch(ChangeEvent("status", "dissolved", payload))
                self.company.clear_strike_off()
        old_strike = previous.company_status_detail == STATUS_DETAIL_STRIKE_OFF
        new_strike = current.company_status_detail == STATUS_DETAIL_STRIKE_OFF
        status = {
            "old_status": previous.company_status,
            "new_status": current.company_status,
            "detail": current.company_status_detail,
        }
        if new_strike and not old_strike:
            # The probe announces a Gazette notice the moment it is filed, with
            # the countdown; the status detail catching up is the same news.
            # Otherwise the filings decide what to say, once this profile is
            # in place (see CompanyRuntime.async_confirm_strike_off).
            if self.company.state.strike_off_notice_on is None:
                self._strike_off_flip = status
        elif old_strike and not new_strike:
            # The probe announced the filing that ended it, when it saw one
            # first; a company struck off is announced as dissolved, not as
            # a strike-off dropped.
            announced = self.company.state.strike_off_discontinued_on is not None
            self.company.clear_strike_off()
            if not announced and current.company_status not in FINISHED_STATUSES:
                dispatch(ChangeEvent("status", "strike-off-discontinued", status))
        if previous.company_name != current.company_name:
            dispatch(
                ChangeEvent(
                    "profile",
                    "name-changed",
                    {
                        "old_value": previous.company_name,
                        "new_value": current.company_name,
                    },
                )
            )
        old_addr = (
            previous.registered_office_address.one_line()
            if previous.registered_office_address
            else None
        )
        new_addr = (
            current.registered_office_address.one_line()
            if current.registered_office_address
            else None
        )
        if old_addr != new_addr:
            dispatch(
                ChangeEvent(
                    "profile",
                    "address-changed",
                    {"old_value": old_addr, "new_value": new_addr},
                )
            )
        if previous.sic_codes != current.sic_codes:
            dispatch(
                ChangeEvent(
                    "profile",
                    "sic-changed",
                    {"old_value": previous.sic_codes, "new_value": current.sic_codes},
                )
            )
        old_ard = (previous.accounts.reference_day, previous.accounts.reference_month)
        new_ard = (current.accounts.reference_day, current.accounts.reference_month)
        if old_ard != new_ard:
            dispatch(
                ChangeEvent(
                    "profile",
                    "accounting-reference-date-changed",
                    {
                        "old_value": f"{old_ard[0]}/{old_ard[1]}"
                        if old_ard[0]
                        else None,
                        "new_value": f"{new_ard[0]}/{new_ard[1]}"
                        if new_ard[0]
                        else None,
                    },
                )
            )

    @callback
    def _async_refresh_finished(self) -> None:
        """Re-evaluate the tier once the new profile is in place, and manage issues."""
        self.company.recompute_tier()
        found = self.last_update_success and self.data is not None
        if found and self.company.state.not_found:
            self.company.state.not_found = False
            async_clear_subentry_issue(
                self.hass, "company_not_found", self.company_number
            )
        if found and self.data is not None:
            # Settle the strike-off first so the rating sees where it stands.
            if self._strike_off_flip is not None:
                flip, self._strike_off_flip = self._strike_off_flip, None
                assert self.config_entry is not None
                self.config_entry.async_create_background_task(
                    self.hass,
                    self.company.async_confirm_strike_off(flip),
                    name=f"{self.name} strike-off",
                )
            else:
                self.company.reconcile_strike_off()
        # Rate before the early return so a company gone from the register
        # honestly shows "unknown" rather than its last band.
        super()._async_refresh_finished()
        if not found or self.data is None:
            return
        if self.data.company_status in FINISHED_STATUSES:
            async_raise_subentry_issue(
                self.hass,
                key="company_dissolved",
                entry_id=self.company.entry.entry_id,
                subentry_id=self.company.subentry.subentry_id,
                placeholders={
                    "number": self.company_number,
                    "company": self.data.company_name,
                },
            )
        else:
            async_clear_subentry_issue(
                self.hass, "company_dissolved", self.company_number
            )


def _officer_payload(officer: Any) -> dict[str, Any]:
    return {
        "name": officer.name,
        "role": officer.officer_role,
        "appointed_on": (officer.appointed_on or officer.appointed_before).isoformat()
        if (officer.appointed_on or officer.appointed_before)
        else None,
        "resigned_on": officer.resigned_on.isoformat() if officer.resigned_on else None,
        "officer_id": officer.officer_id,
        "appointment_id": officer.appointment_id,
    }


class OfficersCoordinator(_CompanyCoordinator[OfficerList]):
    """Officer appointments; refreshed on officer filings and weekly."""

    model = OfficerList
    snapshot_key = Dataset.OFFICERS.value
    driven_by_probe = True

    def interval(self, now: datetime) -> tuple[timedelta, str]:
        """Only the probe refreshes this; the nominal interval is the reconciliation."""
        return timedelta(days=7) * self.multiplier, "weekly reconciliation"

    async def _fetch(self, priority: Priority) -> OfficerList:
        return await self.client.get_officers(self.company_number, priority=priority)

    def _detect_changes(self, previous: OfficerList, current: OfficerList) -> None:
        before = {o.appointment_id or o.name: o for o in previous.items}
        for officer in current.items:
            key = officer.appointment_id or officer.name
            old = before.get(key)
            if old is None:
                self.company.dispatch(
                    ChangeEvent("officer", "appointed", _officer_payload(officer))
                )
            elif old.resigned_on is None and officer.resigned_on is not None:
                self.company.dispatch(
                    ChangeEvent("officer", "resigned", _officer_payload(officer))
                )
            elif old.details_hash != officer.details_hash:
                self.company.dispatch(
                    ChangeEvent("officer", "details-changed", _officer_payload(officer))
                )


def _psc_payload(psc: Any) -> dict[str, Any]:
    return {
        "name": psc.name,
        "psc_kind": psc.kind,
        "natures_of_control": list(psc.natures_of_control),
        "notified_on": psc.notified_on.isoformat() if psc.notified_on else None,
        "ceased_on": psc.ceased_on.isoformat() if psc.ceased_on else None,
        "notification_id": psc.notification_id,
    }


class PscCoordinator(_CompanyCoordinator[PscData]):
    """Persons with significant control and PSC statements."""

    model = PscData
    snapshot_key = Dataset.PSC.value
    driven_by_probe = True

    def interval(self, now: datetime) -> tuple[timedelta, str]:
        """Only the probe refreshes this; the nominal interval is the reconciliation."""
        return timedelta(days=7) * self.multiplier, "weekly reconciliation"

    async def _fetch(self, priority: Priority) -> PscData:
        return await self.client.get_psc(self.company_number, priority=priority)

    def _detect_changes(self, previous: PscData, current: PscData) -> None:
        before = {p.notification_id or p.name: p for p in previous.items}
        for psc in current.items:
            old = before.get(psc.notification_id or psc.name)
            if old is None:
                self.company.dispatch(ChangeEvent("psc", "notified", _psc_payload(psc)))
            elif not old.ceased and psc.ceased:
                self.company.dispatch(ChangeEvent("psc", "ceased", _psc_payload(psc)))
            elif old.details_hash != psc.details_hash:
                self.company.dispatch(
                    ChangeEvent("psc", "details-changed", _psc_payload(psc))
                )
        old_statements = {s.statement_id for s in previous.statements}
        for statement in current.statements:
            if statement.statement_id not in old_statements:
                self.company.dispatch(
                    ChangeEvent(
                        "psc",
                        "statement-added",
                        {
                            "name": statement.linked_psc_name,
                            "psc_kind": "statement",
                            "natures_of_control": [],
                            "notified_on": statement.notified_on.isoformat()
                            if statement.notified_on
                            else None,
                            "ceased_on": statement.ceased_on.isoformat()
                            if statement.ceased_on
                            else None,
                            "statement": statement.statement,
                        },
                    )
                )


def _charge_payload(charge: Charge) -> dict[str, Any]:
    """Return the event payload for a charge: parties, dates, security, filing ids."""
    return charge_payload(charge)


class ChargesCoordinator(_CompanyCoordinator[ChargeList]):
    """Registered charges."""

    model = ChargeList
    snapshot_key = Dataset.CHARGES.value
    driven_by_probe = True

    def interval(self, now: datetime) -> tuple[timedelta, str]:
        """Only the probe refreshes this; the nominal interval is the reconciliation."""
        return timedelta(days=7) * self.multiplier, "weekly reconciliation"

    async def _fetch(self, priority: Priority) -> ChargeList:
        return await self.client.get_charges(self.company_number, priority=priority)

    def _detect_changes(self, previous: ChargeList, current: ChargeList) -> None:
        before = {c.charge_id or c.charge_code: c for c in previous.items}
        for charge in current.items:
            old = before.get(charge.charge_id or charge.charge_code)
            if old is None:
                event_type = "acquired" if charge.acquired_on else "created"
                self.company.dispatch(
                    ChangeEvent("charge", event_type, _charge_payload(charge))
                )
            elif old.status != charge.status:
                if charge.is_satisfied:
                    self.company.dispatch(
                        ChangeEvent("charge", "satisfied", _charge_payload(charge))
                    )
                elif charge.status == "part-satisfied":
                    self.company.dispatch(
                        ChangeEvent("charge", "part-satisfied", _charge_payload(charge))
                    )


class InsolvencyCoordinator(_CompanyCoordinator[Insolvency]):
    """Insolvency cases."""

    model = Insolvency
    snapshot_key = Dataset.INSOLVENCY.value
    driven_by_probe = True

    def interval(self, now: datetime) -> tuple[timedelta, str]:
        """Only the probe refreshes this; the nominal interval is the reconciliation."""
        return timedelta(days=7) * self.multiplier, "weekly reconciliation"

    async def _fetch(self, priority: Priority) -> Insolvency:
        return await self.client.get_insolvency(self.company_number, priority=priority)


class StructureCoordinator(_CompanyCoordinator[Structure]):
    """Registers, exemptions and UK establishments, monthly."""

    model = Structure
    snapshot_key = Dataset.STRUCTURE.value
    driven_by_probe = True

    def interval(self, now: datetime) -> tuple[timedelta, str]:
        """Monthly."""
        return timedelta(days=30) * self.multiplier, "monthly"

    async def _fetch(self, priority: Priority) -> Structure:
        return await self.client.get_structure(self.company_number, priority=priority)


# ---------------------------------------------------------------- officers


class OfficerRuntime(_Runtime):
    """Everything set up for one tracked officer."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: CompaniesHouseConfigEntry,
        subentry: ConfigSubentry,
        client: CompaniesHouseClient,
        store: ChangeStore,
        *,
        officer_id: str,
        officer_name: str,
        date_of_birth: DateOfBirth | None,
        officer_ids: list[str] | None = None,
        watch_companies: bool = False,
        notify_instantly: bool = False,
        in_weekly_report: bool = True,
    ) -> None:
        """Create the coordinators for an officer."""
        super().__init__(
            hass,
            subentry,
            store,
            notify_instantly=notify_instantly,
            in_weekly_report=in_weekly_report,
        )
        self.entry = entry
        self.officer_id = officer_id
        # The main record first, then any others followed as the same person.
        self.officer_ids = [officer_id] + [
            i for i in (officer_ids or []) if i != officer_id
        ]
        self.configured_name = officer_name
        self.date_of_birth = date_of_birth
        self.watch_companies = watch_companies
        self.state: OfficerState = store.officer(officer_id)
        self.appointments = AppointmentsCoordinator(hass, entry, client, store, self)
        self.disqualification = DisqualificationCoordinator(
            hass, entry, client, store, self
        )
        self.records = RecordsCoordinator(hass, entry, client, store, self)

    @property
    def coordinators(self) -> dict[OfficerDataset, CompaniesHouseCoordinator[Any]]:
        """Return the officer coordinators."""
        return {
            OfficerDataset.APPOINTMENTS: self.appointments,
            OfficerDataset.DISQUALIFICATION: self.disqualification,
            OfficerDataset.RECORDS: self.records,
        }

    @property
    def known_date_of_birth(self) -> DateOfBirth | None:
        """Return the register's date of birth, else the one saved at setup."""
        if self.appointments.data is not None and self.appointments.data.date_of_birth:
            return self.appointments.data.date_of_birth
        return self.date_of_birth

    def _watched_companies(self) -> set[str]:
        return {
            s.unique_id or ""
            for s in self.entry.subentries.values()
            if s.subentry_type == SUBENTRY_TYPE_COMPANY
        }

    def followed_records(self) -> set[str]:
        """Return every register record followed by any person, not just this one.

        Two people set up from two records of the same person must not pool
        each other's records, or every appointment would count twice.
        """
        followed: set[str] = set(self.officer_ids)
        for sub in self.entry.subentries.values():
            if sub.subentry_type != SUBENTRY_TYPE_OFFICER:
                continue
            followed.add(str(sub.data.get(CONF_OFFICER_ID, sub.unique_id or "")))
            followed.update(str(i) for i in sub.data.get(CONF_OFFICER_IDS) or [])
        return followed

    async def async_watch_companies(self) -> None:
        """Add every company the person currently holds a role at.

        Each one becomes a watched company of its own, labelled with the
        person's name, and is started in place by the entry's update listener.
        """
        if not self.watch_companies or self.appointments.data is None:
            return
        watched = self._watched_companies()
        added = False
        for appointment in self.appointments.data.active:
            number = appointment.company_number
            if not number or number in watched:
                continue
            watched.add(number)
            name = appointment.company_name or number
            self.hass.config_entries.async_add_subentry(
                self.entry,
                ConfigSubentry(
                    data=MappingProxyType(
                        {
                            CONF_COMPANY_NUMBER: number,
                            CONF_COMPANY_NAME: name,
                            CONF_DATASETS: [d.value for d in OPTIONAL_DATASETS],
                            CONF_CLOSE_WATCH: False,
                            CONF_LABEL: self.officer_name,
                        }
                    ),
                    subentry_type=SUBENTRY_TYPE_COMPANY,
                    title=f"{name} ({self.officer_name})",
                    unique_id=number,
                ),
            )
            LOGGER.info(
                "Now watching %s (%s) because %s holds a role there",
                name,
                number,
                self.officer_name,
            )
            self.dispatch(
                ChangeEvent(
                    "appointment",
                    "company-now-watched",
                    appointment.event_payload(),
                )
            )
            added = True
        if added:
            # The "watched" flags on the person's sensors change at once.
            self.appointments.async_update_listeners()

    async def async_add_records(self, officer_ids: list[str]) -> None:
        """Follow more register records as this same person."""
        new = [i for i in officer_ids if i not in self.officer_ids]
        if not new:
            return
        self.officer_ids = [*self.officer_ids, *new]
        self.hass.config_entries.async_update_subentry(
            self.entry,
            self.subentry,
            data={**self.subentry.data, CONF_OFFICER_IDS: self.officer_ids},
        )
        await self.appointments.async_refresh_now()
        self.records.async_update_listeners()

    @property
    def register_name(self) -> str:
        """Return the name as the register spells it, for searches."""
        if self.appointments.data is not None and self.appointments.data.name:
            return self.appointments.data.name
        return self.configured_name

    @property
    def officer_name(self) -> str:
        """Return the name to show: the one chosen in settings, else the register's.

        The register can hold several records for one person, so the chosen
        name is what tells "Alex (main record)" from "Alex (Holdco record)".
        """
        return self.configured_name or self.register_name

    def _bus_context(self) -> dict[str, Any]:
        return {"officer_id": self.officer_id, "officer_name": self.officer_name}

    def _describe(self, event: ChangeEvent) -> tuple[str, str, str]:
        return describe_change(
            event.kind, event.event_type, event.payload, subject=self.officer_name
        )

    async def async_first_refresh(self) -> None:
        """Refresh both coordinators once at setup."""
        for coordinator in self.coordinators.values():
            coordinator.load_snapshot()
        for coordinator in self.coordinators.values():
            await coordinator.async_refresh()

    @callback
    def rerate_companies(self) -> None:
        """Re-rate every watched company: this person's record feeds their ratings."""
        runtime = getattr(self.entry, "runtime_data", None)
        if runtime is None:
            return
        for company in runtime.companies.values():
            if company.profile.data is not None:
                company.recompute_risk()

    async def async_shutdown(self) -> None:
        """Stop both coordinators."""
        for coordinator in self.coordinators.values():
            await coordinator.async_shutdown()


class _OfficerCoordinator[DataT: StorableModel](CompaniesHouseCoordinator[DataT]):
    period: timedelta

    def __init__(
        self,
        hass: HomeAssistant,
        entry: CompaniesHouseConfigEntry,
        client: CompaniesHouseClient,
        store: ChangeStore,
        officer: OfficerRuntime,
    ) -> None:
        super().__init__(
            hass,
            entry,
            client,
            store,
            officer.state.snapshots,
            name=f"{DOMAIN} officer {officer.officer_id} {self.snapshot_key}",
        )
        self.officer = officer

    def _slot(self, now: datetime) -> datetime:
        raise NotImplementedError

    def interval(self, now: datetime) -> tuple[timedelta, str]:
        """Nominal period, scaled by the multiplier."""
        return self.period * self.multiplier, "hash spread"

    def _delay(self, now: datetime) -> tuple[timedelta, str]:
        """Run at the officer's hash-spread slot rather than a plain interval."""
        if self._retry_after is not None:
            delay, self._retry_after = timedelta(seconds=self._retry_after), None
            return delay, "retry after"
        slot = self._slot(now)
        if self.multiplier > 1:
            slot = slot + (self.period * (self.multiplier - 1))
        return max(slot - now, timedelta(minutes=1)), "hash spread slot"


class AppointmentsCoordinator(_OfficerCoordinator[AppointmentList]):
    """An officer's appointments across every company, daily."""

    model = AppointmentList
    snapshot_key = OfficerDataset.APPOINTMENTS.value
    period = timedelta(days=1)

    def _slot(self, now: datetime) -> datetime:
        return appointments_next_run(self.officer.officer_id, now, self.fetched_at)

    async def _fetch(self, priority: Priority) -> AppointmentList:
        """Fetch the main record, then pool in any other records of the person."""
        primary = await self.client.get_officer_appointments(
            self.officer.officer_id, priority=priority
        )
        others: list[AppointmentList] = []
        for officer_id in self.officer.officer_ids[1:]:
            try:
                others.append(
                    await self.client.get_officer_appointments(
                        officer_id, priority=priority
                    )
                )
            except CompaniesHouseNotFoundError:
                LOGGER.warning(
                    "Register record %s of %s no longer exists; skipping it",
                    officer_id,
                    self.officer.officer_name,
                )
        if not others:
            return primary
        return AppointmentList.merge(primary, others)

    def _on_not_found(self) -> None:
        self.officer.state.not_found = True
        async_raise_subentry_issue(
            self.hass,
            key="officer_not_found",
            entry_id=self.officer.entry.entry_id,
            subentry_id=self.officer.subentry.subentry_id,
            placeholders={
                "officer_id": self.officer.officer_id,
                "name": self.officer.officer_name,
            },
        )

    @callback
    def _async_refresh_finished(self) -> None:
        """Clear the not found issue, then pick up any company newly joined."""
        if (
            self.last_update_success
            and self.data is not None
            and self.officer.state.not_found
        ):
            self.officer.state.not_found = False
            async_clear_subentry_issue(
                self.hass, "officer_not_found", self.officer.officer_id
            )
        if self.last_update_success and self.officer.watch_companies:
            self.hass.async_create_task(self.officer.async_watch_companies())
        if self.last_update_success and self.officer.ready:
            self.officer.rerate_companies()

    def _detect_changes(
        self, previous: AppointmentList, current: AppointmentList
    ) -> None:
        before = {a.key: a for a in previous.items}
        for appointment in current.items:
            old = before.get(appointment.key)
            if old is None:
                self.officer.dispatch(
                    ChangeEvent("appointment", "appointed", appointment.event_payload())
                )
            elif old.resigned_on is None and appointment.resigned_on is not None:
                self.officer.dispatch(
                    ChangeEvent("appointment", "resigned", appointment.event_payload())
                )
            elif old.company_status != appointment.company_status:
                self.officer.dispatch(
                    ChangeEvent(
                        "appointment",
                        "company-status-changed",
                        {
                            **appointment.event_payload(),
                            "old_status": old.company_status,
                        },
                    )
                )


def _normalise_name(name: str) -> tuple[str, str]:
    """Split a register name into (surname, first forename), casefolded.

    Handles ``SURNAME, Forename Other`` and ``Forename Other SURNAME``. The
    register prints surnames in capitals, which is the tie breaker for the
    second form.
    """
    cleaned = " ".join(name.replace(".", " ").split())
    if "," in cleaned:
        surname, _, rest = cleaned.partition(",")
        first = rest.split()
        return surname.strip().casefold(), (first[0].casefold() if first else "")
    parts = [p for p in cleaned.split() if p.casefold() not in _TITLES]
    if not parts:
        return "", ""
    capitals = [p for p in parts if p.isupper() and len(p) > 1]
    surname = capitals[-1] if capitals else parts[-1]
    others = [p for p in parts if p != surname]
    return surname.casefold(), (others[0].casefold() if others else "")


_TITLES = frozenset(
    {"mr", "mrs", "ms", "miss", "dr", "sir", "dame", "lord", "lady", "prof"}
)


def match_disqualification(
    officer_name: str,
    date_of_birth: DateOfBirth | None,
    search: JsonDict,
) -> tuple[DisqualificationMatch | None, list[DisqualificationMatch]]:
    """Return the exact match, if any, and every candidate.

    Exact means surname, first forename and month and year of birth all agree.
    Anything weaker is only a possible match and never flips the sensor.
    """
    target_surname, target_forename = _normalise_name(officer_name)
    exact: DisqualificationMatch | None = None
    candidates: list[DisqualificationMatch] = []
    for item in search.get("items") or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", ""))
        dob = DateOfBirth.from_api(item.get("date_of_birth"))
        raw_links = item.get("links")
        links: JsonDict = raw_links if isinstance(raw_links, dict) else {}
        candidate_id = str(links.get("self", "")).rstrip("/").rsplit("/", 1)[-1] or None
        surname, forename = _normalise_name(title)
        names_match = (
            surname == target_surname and forename == target_forename and bool(surname)
        )
        dob_match = (
            date_of_birth is not None
            and dob is not None
            and date_of_birth.month == dob.month
            and date_of_birth.year == dob.year
        )
        match = DisqualificationMatch(
            title=title,
            date_of_birth=dob,
            address_snippet=item.get("address_snippet")
            if isinstance(item.get("address_snippet"), str)
            else None,
            disqualified_officer_id=candidate_id,
            exact=names_match and dob_match,
        )
        if match.exact and exact is None:
            exact = match
        else:
            candidates.append(match)
    return exact, candidates


class DisqualificationCoordinator(_OfficerCoordinator[DisqualificationResult]):
    """Weekly check of the disqualified directors register, matched honestly."""

    model = DisqualificationResult
    snapshot_key = OfficerDataset.DISQUALIFICATION.value
    period = timedelta(days=7)

    def _slot(self, now: datetime) -> datetime:
        return disqualification_next_run(self.officer.officer_id, now, self.fetched_at)

    async def _fetch(self, priority: Priority) -> DisqualificationResult:
        name = self.officer.register_name
        dob = self.officer.date_of_birth
        appointments = self.officer.appointments.data
        if appointments is not None and appointments.date_of_birth is not None:
            dob = appointments.date_of_birth
        search = await self.client.search_disqualified_officers(name, priority=priority)
        exact, candidates = match_disqualification(name, dob, search)
        result = DisqualificationResult(
            checked_on=dt_util.now().date(),
            disqualified=exact is not None,
            possible_matches=candidates[:10],
        )
        if exact is not None and exact.disqualified_officer_id:
            detail = await self.client.get_disqualification(
                exact.disqualified_officer_id, "natural", priority=priority
            )
            disqualifications = (detail or {}).get("disqualifications") or []
            latest: JsonDict = (
                disqualifications[-1]
                if disqualifications and isinstance(disqualifications[-1], dict)
                else {}
            )
            raw_reason = latest.get("reason")
            reason: JsonDict = raw_reason if isinstance(raw_reason, dict) else {}
            result = DisqualificationResult(
                checked_on=result.checked_on,
                disqualified=True,
                possible_matches=result.possible_matches,
                disqualified_from=parse_date(latest.get("disqualified_from")),
                disqualified_until=parse_date(latest.get("disqualified_until")),
                reason=reason.get("description_identifier")
                if isinstance(reason.get("description_identifier"), str)
                else None,
                company_names=[str(n) for n in latest.get("company_names") or []],
            )
        return result

    @callback
    def _async_refresh_finished(self) -> None:
        """Re-rate the companies this person sits on: disqualification is scored."""
        if self.last_update_success and self.officer.ready:
            self.officer.rerate_companies()

    def _detect_changes(
        self, previous: DisqualificationResult, current: DisqualificationResult
    ) -> None:
        if current.disqualified and not previous.disqualified:
            self.officer.dispatch(
                ChangeEvent(
                    "appointment",
                    "disqualified",
                    {
                        "disqualified_from": current.disqualified_from.isoformat()
                        if current.disqualified_from
                        else None,
                        "disqualified_until": current.disqualified_until.isoformat()
                        if current.disqualified_until
                        else None,
                        "reason": current.reason,
                        "company_names": current.company_names,
                    },
                )
            )


def match_records(
    officer_name: str,
    date_of_birth: DateOfBirth | None,
    known_ids: Iterable[str],
    search: JsonDict,
) -> tuple[list[str], list[RecordCandidate]]:
    """Split a name search into records that are surely this person, and maybes.

    Sure means the surname, first forename and month and year of birth all
    agree, which is the same test used against the disqualified register.
    Records already followed are left out of both lists.
    """
    target_surname, target_forename = _normalise_name(officer_name)
    known = set(known_ids)
    found: list[str] = []
    possible: list[RecordCandidate] = []
    for item in search.get("items") or []:
        if not isinstance(item, dict):
            continue
        raw_links = item.get("links")
        links: JsonDict = raw_links if isinstance(raw_links, dict) else {}
        officer_id = officer_id_from_link(links.get("self"))
        if not officer_id or officer_id in known:
            continue
        title = str(item.get("title", ""))
        surname, forename = _normalise_name(title)
        if not surname or surname != target_surname or forename != target_forename:
            continue
        dob = DateOfBirth.from_api(item.get("date_of_birth"))
        if (
            date_of_birth is not None
            and dob is not None
            and dob.month == date_of_birth.month
            and dob.year == date_of_birth.year
        ):
            found.append(officer_id)
            continue
        possible.append(
            RecordCandidate(
                officer_id=officer_id,
                title=title,
                date_of_birth=dob,
                address_snippet=item.get("address_snippet")
                if isinstance(item.get("address_snippet"), str)
                else None,
                appointment_count=item.get("appointment_count")
                if isinstance(item.get("appointment_count"), int)
                else None,
            )
        )
    return found, possible


class RecordsCoordinator(_OfficerCoordinator[RecordSearch]):
    """Weekly search of the register for new records of a followed person.

    The register opens a fresh record whenever someone is appointed with
    slightly different details, so a new company can appear under a record
    nobody follows yet. A record whose name and date of birth both match is
    followed automatically; a name-only match is only listed.
    """

    model = RecordSearch
    snapshot_key = OfficerDataset.RECORDS.value
    period = timedelta(days=7)

    def _slot(self, now: datetime) -> datetime:
        return records_next_run(self.officer.officer_id, now, self.fetched_at)

    async def _fetch(self, priority: Priority) -> RecordSearch:
        try:
            search = await self.client.search_officers(
                self.officer.register_name, items_per_page=50, priority=priority
            )
        except CompaniesHouseNotFoundError:
            # A search with no hits answers 404.
            search = {"items": []}
        found, possible = match_records(
            self.officer.register_name,
            self.officer.known_date_of_birth,
            self.officer.followed_records(),
            search,
        )
        return RecordSearch(
            checked_on=dt_util.now().date(),
            found=found,
            possible_matches=possible[:10],
        )

    @callback
    def _async_refresh_finished(self) -> None:
        """Follow any record found, then refresh the appointments."""
        if not self.last_update_success or self.data is None:
            return
        followed = self.officer.followed_records()
        new = [i for i in self.data.found if i not in followed]
        if not new:
            return
        for officer_id in new:
            self.officer.dispatch(
                ChangeEvent(
                    "appointment",
                    "new-record",
                    {"officer_id": officer_id, "name": self.officer.register_name},
                )
            )
        self.hass.async_create_task(self.officer.async_add_records(new))


# ---------------------------------------------------------------- account


@dataclass(frozen=True)
class AccountStatus:
    """Diagnostics for the service device."""

    rate_limit: RateLimitStatus
    last_success: datetime | None
    last_error: str | None
    companies_monitored: int
    officers_monitored: int
    next_probe: datetime | None
    next_probe_company: str | None


class AccountCoordinator(DataUpdateCoordinator[AccountStatus]):
    """Snapshots the limiter every minute. Makes no requests of its own."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: CompaniesHouseConfigEntry,
        client: CompaniesHouseClient,
        companies: Callable[[], Iterable[CompanyRuntime]],
        officers: Callable[[], Iterable[OfficerRuntime]],
    ) -> None:
        """Initialise with accessors for the runtimes."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} account",
            update_interval=ACCOUNT_INTERVAL,
        )
        self.client = client
        self._companies = companies
        self._officers = officers

    def next_probe(self) -> tuple[datetime, str] | None:
        """Return the soonest scheduled probe and its company, live."""
        soonest: tuple[datetime, str] | None = None
        for company in self._companies():
            if company.probe.next_run is not None and (
                soonest is None or company.probe.next_run < soonest[0]
            ):
                soonest = (company.probe.next_run, company.company_name)
        return soonest

    async def _async_update_data(self) -> AccountStatus:
        assert self.config_entry is not None
        if self.client.limiter.persistently_throttled():
            async_raise_rate_limited(self.hass, self.config_entry.entry_id)
        else:
            async_clear_rate_limited(self.hass, self.config_entry.entry_id)
        companies = list(self._companies())
        next_probe = self.next_probe()
        return AccountStatus(
            rate_limit=self.client.limiter.status(),
            last_success=self.client.last_success,
            last_error=self.client.last_error,
            companies_monitored=len(companies),
            officers_monitored=len(list(self._officers())),
            next_probe=next_probe[0] if next_probe else None,
            next_probe_company=next_probe[1] if next_probe else None,
        )


__all__ = [
    "AccountCoordinator",
    "AccountStatus",
    "AppointmentsCoordinator",
    "ChangeEvent",
    "ChargesCoordinator",
    "CompaniesHouseConfigEntry",
    "CompaniesHouseCoordinator",
    "CompanyRuntime",
    "DisqualificationCoordinator",
    "InsolvencyCoordinator",
    "OfficerRuntime",
    "OfficersCoordinator",
    "ProbeCoordinator",
    "ProfileCoordinator",
    "PscCoordinator",
    "StructureCoordinator",
    "match_disqualification",
    "signal_changes",
    "signal_new_company",
    "signal_new_officer",
    "signal_risk",
    "signal_tier",
]
