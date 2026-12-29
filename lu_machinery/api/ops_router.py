"""Read-only ops surfaces: test slots, high-load samples, firing alerts, the disk census,
open journal incidents and the daily tool readiness check."""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import logging
import math
import re
import time
import urllib.parse
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from lu_machinery.common import json_depth, test_slots
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.config_layer import load_config_data
from lu_machinery.dispatcher import placement
from lu_machinery.hygiene import disk_census
from lu_machinery.ops import tool_readiness
from lu_machinery.orchestration.fleet_repos import FleetRepo, FleetRepoError
from lu_machinery.telemetry import reader as telemetry_reader

from . import config as api_config
from . import git_hygiene_router, load_samples, panel_values
from .monitor_context import MonitorContext, get_ctx
from .occupancy import PRODUCTION_LINUX_HOST_ID, parse_host_id_map
from .occupancy_sanitize import opaque_host_id
from .state_helpers import (
    cache_get_or_compute,
    cache_get_or_compute_async,
    cache_get_stored,
    ctx_scoped_ttl_key,
)
from .subscriptions import POOL_IDS

logger = logging.getLogger(__name__)

router = APIRouter(tags=["ops"])


_SERVER_SLOTS: Mapping[str, Any] = load_config_data("monitor_schedule.yaml")["server_test_slots"]
SERVER_SLOTS_INTERVAL_S = float(_SERVER_SLOTS["interval_s"])
SERVER_SLOTS_TIMEOUT_S = float(_SERVER_SLOTS["timeout_s"])


def _server_slots() -> dict[str, object]:
    """Test-slot counts of each placement server, or None for one that does not answer with them.

    A server whose configured name may not be published is not named: the status is then ``incomplete``.
    """
    counts: dict[str, object] = {}
    try:
        config = placement.PlacementConfiguration.load()
    except placement.PlacementError:
        return {"status": "unknown", "servers": counts}
    names = [name for name in sorted(config.servers) if opaque_host_id(name)]
    deadline = time.monotonic() + SERVER_SLOTS_TIMEOUT_S
    for index, name in enumerate(names):
        counts[name] = None
        # A slow peer cannot consume the next peer's share of the request budget.
        timeout = (deadline - time.monotonic()) / (len(names) - index)
        if timeout <= 0:
            continue
        try:
            counts[name] = config.hands(name).test_slots(timeout=timeout)
        except (placement.PlacementError, placement.HandsUnreachable, placement.HandsReplyLost, placement.HandsRefused):
            continue
    return {"status": "ok" if len(names) == len(config.servers) else "incomplete", "servers": counts}


@router.get("/v1/test-slots")
def test_slots_status(ctx: MonitorContext = Depends(get_ctx)) -> dict:
    """Host test-slot pool (#10662): holders by task, the FIFO queue and wait times; never a path.

    A plain ``def``: the status read touches files, so FastAPI runs it off the event loop.
    ``observed_at`` and ``age_s`` describe the source observation. A failed read
    leaves both unknown instead of presenting the request time as freshness;
    ``requested_at`` records the request separately. ``placement_servers`` has the slot counts of
    each other server, cached for ``SERVER_SLOTS_INTERVAL_S``; the rest of the payload is this host's.
    """
    requested_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    payload = test_slots.status()
    payload["requested_at"] = requested_at
    if payload.get("error") is None:
        payload["observed_at"] = requested_at
        payload["age_s"] = 0.0
    else:
        payload["observed_at"] = None
        payload["age_s"] = None
    payload["placement_servers"] = cache_get_or_compute(
        ctx_scoped_ttl_key(ctx, "ops", "server-test-slots"), SERVER_SLOTS_INTERVAL_S, _server_slots)
    return payload


# The host Alertmanager listens on loopback only.
ALERTMANAGER_HOST = "127.0.0.1"
ALERTMANAGER_PORT = 9093
ALERTMANAGER_ALERTS_PATH = "/api/v2/alerts?active=true&silenced=false&inhibited=false"
ALERTS_TTL_S = 15.0
ALERTS_TIMEOUT_S = 3.0
# A second reader may keep a cache hit 15 s old. Include the 3 s collector, 30 s page cycle,
# 8 s HTTP budget and 4 s margin.
ALERTS_STALE_AFTER_S = 60.0
# The dead-man heartbeat fires all the time by design; it proves Alertmanager
# is evaluating, so it is reported as a flag and not listed as a firing alert.
HEARTBEAT_ALERTNAMES = frozenset({"Watchdog"})
# Alertmanager v2 alert states; anything else is a malformed reading.
ALERT_STATES = frozenset({"active", "suppressed", "unprocessed"})
_STATE_ROOT_DISK_GROWTH = "StateRootDiskGrowth"
# Public names and copy for firing alert rows: (title, meaning, next step, subject kind(s)).
# The disk growth family uses one public name so its per-root suffixes stay server-side.
# Unlisted names become UnrecognizedAlert. Rule annotations stay server-side.
# Subject kinds name the fixed/configured-set label(s) that identify what the alert is about;
# any value outside its set and any unlisted label stay server-side.
_ALERT_TEXT: dict[str, tuple[str, str, str, str | tuple[str, ...] | None]] = {
    "AccessEndsNow": (
        "Access or plan is ending", "A plan, key or certificate ends within three days or has already ended.",
        "The CTO gets the owner's decision today: renew it, or remove its end date once it is meant to be over.", None),
    "AccessEndsSoon": (
        "Access or plan ends soon", "A plan, key or bot access ends within two weeks.",
        "The CTO asks the owner to renew it or let it end, and records the new end date.", None),
    "AlloyScrapeDown": (
        "Collector metrics unavailable", "The monitoring system cannot read the collector's metrics.",
        "The infrastructure lane checks the collector and restores metrics collection.", None),
    "ApprovedNotLanded30m": (
        "Approved change not merged", "A change has had its approval for over 30 minutes but has not merged.",
        "The owning worker or the CTO lands it, or says why it is held.", "repo"),
    "BackupSuccessOverdue": (
        "Scheduled data copy overdue", "The regular data copy has not completed successfully in time.",
        "The infrastructure lane checks the last run and repeats it.", "host"),
    "BotGatewayDeliveryUnwaked": (
        "Bot message is waiting", "A message for a bot has waited over five minutes without waking it.",
        "The infrastructure lane checks the recovery job and its failed wakes.", None),
    "BotGatewayWakeProbeFailed": (
        "Bot wake readings unavailable", "The readings that show whether bots are woken are missing or stale.",
        "The infrastructure lane restores the reading.", None),
    "CappedScopeOomKill": (
        "Limited task hit its memory cap", "A task running under a memory limit was stopped for using too much memory.",
        "Informational: the limit did its job. The task owner may rerun it or raise the limit.", ("unit", "host")),
    "CertExpirySoon": (
        "Certificate expires soon", "A security certificate is close to its end date.",
        "The infrastructure lane renews it before it expires.", None),
    "CfRunnerStuck": (
        "Check runner is stuck", "A continuous-integration job has stopped making progress.",
        "The infrastructure lane cancels and reruns it.", "repo"),
    "CgroupCapOomKill": (
        "Task hit its memory cap", "A task was stopped for using more memory than its limit allows.",
        "The task owner reduces its memory use or raises the limit.", ("unit", "host")),
    "CiRecoveriesOver3PerDay": (
        "Too many CI recoveries today", "More than three infrastructure recoveries of checks happened in one day.",
        "The CTO looks for the common cause before more reruns.", "repo"),
    "CleanupJobStale": (
        "Cleanup job has not succeeded", "A scheduled cleanup job has not completed successfully in time.",
        "The infrastructure lane reads the job's log and fixes the first error.", ("unit", "host")),
    "CleanupOutputMissing": (
        "Cleanup result is missing", "A cleanup job was due but has not recorded a successful run.",
        "The infrastructure lane checks why the job did not finish and runs it again.", ("unit", "host")),
    "CliHealthBehind": (
        "Command-line tool is out of date", "An installed agent tool is older than the latest release.",
        "The tool is updated at the next maintenance pass.", "cli"),
    "CliHealthCheckFailed": (
        "Command-line tool health check failed", "The routine health check of an agent tool did not pass.",
        "The infrastructure lane reads the check result and repairs the tool.", "cli"),
    "CliHealthSignedOut": (
        "Command-line tool is signed out", "An agent tool is not signed in, so it cannot run work.",
        "The operator signs the account in again.", "cli"),
    "CliHealthTextfileStale": (
        "Tool health report is stale", "The tool health report has not been refreshed recently.",
        "The infrastructure lane restarts the report job.", None),
    "ControlPlanePgBackupTelemetryStale": (
        "Database backup report is stale", "The database backup report has not been refreshed in time.",
        "The infrastructure lane checks and restores backup reporting.", None),
    "ControlPlanePgRepo2BackupOverdue": (
        "Secondary database backup overdue", "The secondary database backup is older than allowed.",
        "The infrastructure lane checks the last backup and runs a fresh one.", None),
    "ControlPlanePgRepo2FullBackupOverdue": (
        "Full secondary database backup overdue", "The last full secondary database backup is older than allowed.",
        "The infrastructure lane checks the backup schedule and runs a full backup.", None),
    "ControlPlanePgRepoArchiveBehind": (
        "Backup archive falling behind", "The database backup archive is behind the latest changes.",
        "The infrastructure lane checks the archive status and clears the backlog.", None),
    "ControlPlanePgRepoUnhealthy": (
        "Database backup check failed", "A database backup store failed its health check.",
        "The infrastructure lane checks the failed reading and restores backup health.", None),
    "ControlPlanePgWalArchiveFailing": (
        "Database change log archive failing", "The database cannot finish archiving its change logs.",
        "The infrastructure lane checks the archive errors and restores archiving.", None),
    "ControlPlanePgWalArchiveLagging": (
        "Database change log archive delayed", "Database change logs are taking too long to archive.",
        "The infrastructure lane finds the delay and checks that archiving catches up.", None),
    "CtoCoordinatorUnresponsive": (
        "Coordinator is not responding", "The coordinating agent has left a question unanswered or shown no activity for too long.",
        "The infrastructure lane checks its session and wakes or restarts it.", None),
    "CtoCriticalIncident": (
        "Critical alert is not clearing", "Another critical alert keeps firing and has not been resolved.",
        "The CTO opens that alert in this list and makes sure its next step is being done.", "incident"),
    "CtoNoLiveCli": (
        "No live coordinator session", "The coordinating agent has no running session.",
        "The launcher restarts it; the infrastructure lane checks if it does not return.", None),
    "CtoWatchCheckFailing": (
        "Coordinator check keeps failing", "One of the coordinator's scheduled checks has not succeeded for three runs.",
        "The infrastructure lane reads its log and repairs it.", ("unit", "source", "category", "reason")),
    "CtoWatchDown": (
        "Coordinator checks have stopped", "The job that runs the coordinator's scheduled checks is not running.",
        "The infrastructure lane restores the job.", None),
    "DatasetCopyMissing": (
        "Dataset copy is missing", "The scheduled copy of the datasets did not finish or is incomplete.",
        "The infrastructure lane checks what the last run left out and repeats the copy.", "host"),
    "DiskAlmostFull": (
        "Storage is almost full", "Free storage is running low.",
        "The infrastructure lane clears old data before it fills.", "host"),
    "DiskCritical": (
        "Storage is critically full", "Free storage is nearly gone and work may start failing.",
        "The infrastructure lane clears space now.", "host"),
    "DiskCensusCategoryGrowth": (
        "Storage category growing fast", "One kind of stored data grew much faster than usual over the last day.",
        "The infrastructure lane finds what is writing it and whether retention should catch it.", ("category", "host")),
    "DiskCensusCategoryOverLimit": (
        "Stored data past its retention limit", "One kind of stored data holds items older than its agreed limit.",
        "The retention job or its owner removes the expired items.", ("category", "host")),
    "DiskCensusIncomplete": (
        "Disk census is incomplete", "The disk census could not account for all used space within its tolerance.",
        "The infrastructure lane reads the census reason and fixes access or the time budget.", ("reason", "host")),
    "DiskCensusStale": (
        "Disk census has not run", "The hourly disk census has not reported for several hours.",
        "The infrastructure lane checks the census timer and its last run.", "host"),
    "DriverKeeperCollectErrors": (
        "Driver keeper cannot collect state", "The service that watches drivers failed to collect their state.",
        "The infrastructure lane reads its log and repairs it.", None),
    "DriverKeeperCtoInboxWait": (
        "Coordinator inbox is waiting", "Messages to the coordinator have waited longer than usual.",
        "The coordinator drains its inbox on its next turn.", None),
    "DriverKeeperCtoInboxWaitLong": (
        "Coordinator inbox waiting too long", "Messages to the coordinator have waited a long time unread.",
        "The infrastructure lane checks that the coordinator is alive and reading.", None),
    "DriverKeeperHealthStale": (
        "Driver health reading is stale", "The driver health reading has not been refreshed recently.",
        "The infrastructure lane checks the keeper service.", None),
    "DriverKeeperLaneAlert": (
        "A work lane raised an alert", "A lane driver reported a problem with its own work.",
        "The lane's driver handles it; the CTO steps in if it persists.", None),
    "DriverKeeperStale": (
        "Driver keeper is not reporting", "The service that watches drivers has stopped reporting.",
        "The infrastructure lane restarts it.", None),
    "DriverPaneNoLiveCli": (
        "A driver has no live session", "A lane driver is running without a live agent session.",
        "The launcher restarts the session.", None),
    "DriverTextfileStale": (
        "Driver report is stale", "The driver status report has not been refreshed recently.",
        "The infrastructure lane restarts the report job.", None),
    "EvidenceStoreCheckFailed": (
        "Evidence storage check failed", "A check of stored evidence returned an error.",
        "The infrastructure lane reads the failed check and fixes the cause.", ("reason", "source")),
    "EvidenceStoreCheckStale": (
        "Evidence storage check is stale", "The evidence storage check has not reported in time.",
        "The infrastructure lane checks the scheduled run and restores reporting.", None),
    "EvidenceStoreCopyFailed": (
        "Evidence copy failed", "A copy of stored evidence did not complete successfully.",
        "The infrastructure lane checks the failed run and retries the copy.", ("reason", "source")),
    "EvidenceStoreUnexpectedBucket": (
        "Unexpected evidence storage container", "The evidence check detected a storage container it did not expect.",
        "The infrastructure lane checks whether the container belongs in the inventory.", ("reason", "source")),
    "EvidenceStoreUsageJump": (
        "Evidence storage use rose quickly", "Evidence storage use increased much faster than expected.",
        "The infrastructure lane checks what caused the increase.", ("reason", "source")),
    "FleetCommsCollectionFailed": (
        "Messaging status unavailable", "The agent messaging status could not be collected.",
        "The infrastructure lane checks the messaging service.", None),
    "FleetCommsNewDeadLetters": (
        "Messages could not be delivered", "Some agent messages failed delivery for good.",
        "The CTO reads the failed messages and resends what matters.", None),
    "FleetCommsNewFailedDeliveries": (
        "Message deliveries are failing", "Some agent message deliveries failed.",
        "The infrastructure lane checks the recipients and retries.", None),
    "FleetCommsNewFailedJobs": (
        "Messaging jobs are failing", "Some agent messaging jobs failed.",
        "The infrastructure lane reads the job errors and repairs them.", None),
    "GitHubActionsRunQueuedTooLong": (
        "A CI run has waited too long", "A GitHub Actions run has been queued far longer than usual.",
        "It starts when a runner frees up; the infrastructure lane checks runner capacity.", "repo"),
    "GoatCounterExporterStale": (
        "Visit metrics are stale", "The collector has not refreshed the website visit metrics in time.",
        "The infrastructure lane checks the collector and restores the readings.", "source"),
    "GoatCounterHistoryDown": (
        "Visitor history unavailable", "The store of past visitor numbers is not answering.",
        "The infrastructure lane restarts it and restores the missing days.", None),
    "GoatCounterHistoryStale": (
        "Visitor history is stale", "The store of past visitor numbers receives no new daily figures.",
        "The infrastructure lane checks the daily visitor report and restores it.", None),
    "GoatCounterSiteZeroVisits": (
        "No website visits reported", "The visit metrics show zero visits for a site.",
        "The infrastructure lane checks whether visits are being recorded.", None),
    "GoatCounterSourceDown": (
        "Visit metrics source unavailable", "The collector cannot read the source of the website visit metrics.",
        "The infrastructure lane checks the source and restores the readings.", "source"),
    "HelperCheckOverdue": (
        "Helper check is overdue", "The regular round of the helper has not finished in time.",
        "The CTO checks the helper's timer and its last run.", None),
    "HelperProjectsFailed": (
        "Helper projects not saved", "Some helper projects could not be fetched, created or saved.",
        "The CTO finds the project that fails and repairs it.", None),
    "HelperRequestWaiting": (
        "Helper request is waiting", "A question, a request or finished work has waited too long.",
        "The CTO answers it or clears what blocks it.", None),
    "HostCheckFailed": (
        "Daily server check failed", "The last daily check of a server found a fault or could not read something.",
        "The infrastructure lane reads the result of the check and repairs what failed.", "host"),
    "HostCheckOverdue": (
        "Daily server check has not run", "The daily check of a server has not reported in time.",
        "The infrastructure lane checks the timer and the last run of the check.", "host"),
    "HostCpuPressure": (
        "Processor under pressure", "Work is waiting too long for processor time.",
        "The infrastructure lane finds the work using the most processor time.", "host"),
    "HostMemoryPressure": (
        "Memory is running low", "The machine is short of free memory.",
        "Heavy jobs finish or are stopped; the infrastructure lane finds the cause.", "host"),
    "HostOomKill": (
        "Out of memory: process killed", "The machine ran out of memory and stopped a process.",
        "The infrastructure lane finds which job caused it and limits it.", "host"),
    "HostSettingUnconfirmed": (
        "Server setting not confirmed", "A required setting on a server could not be confirmed.",
        "The CTO checks the setting on that server.", "host"),
    "JobScheduleUnavailable": (
        "Job schedule cannot be read", "The record of when reports and cleanup jobs are due is incomplete or stale, so a missed run could go unnoticed.",
        "The infrastructure lane restores the record and checks for missed runs.", None),
    "ListenerEvidenceUnavailable": (
        "Cannot check open network ports", "The check for unexpected open network ports could not run.",
        "The infrastructure lane restores the check.", "host"),
    "LitestreamReplicaLag": (
        "Database copy is behind", "A replica has fallen behind the latest database changes.",
        "The infrastructure lane checks replication and confirms the copy catches up.", None),
    "LitestreamRestoreUnproven": (
        "Data copy restore not proven", "No recent test shows that a data copy can be restored.",
        "The infrastructure lane fixes the restore test and runs it again.", None),
    "LokiDailyIntakeNearCap": (
        "Log intake nearing its daily limit", "The volume of logs received today is close to its daily limit.",
        "The infrastructure lane checks which sources are sending the most logs.", None),
    "LokiDiskUsageOverBudget": (
        "Logs exceed their storage budget", "Stored logs are using more space than planned.",
        "The infrastructure lane checks log volume and retention.", None),
    "LokiDiskUsageTelemetryStale": (
        "Log storage reading is stale", "Log storage usage has not been measured recently.",
        "The infrastructure lane restores the storage usage reading.", None),
    "LokiIngestionRateLimited": (
        "Log intake is being throttled", "Logs are arriving faster than the service will accept them.",
        "The infrastructure lane checks which sources are sending too many logs.", None),
    "LokiRulerEvaluationFailed": (
        "Log rule evaluation failed", "The log service could not evaluate a rule.",
        "The infrastructure lane checks the evaluation error and fixes the cause.", None),
    "LokiScrapeDown": (
        "Log service metrics unavailable", "The monitoring system cannot read the log service's metrics.",
        "The infrastructure lane restores the metrics reading.", None),
    "LuApiProbeDown": (
        "Monitor API is not answering", "The Monitor API failed its health probe.",
        "The infrastructure lane restarts it.", None),
    "LuApiProbeSlow": (
        "Monitor API is slow", "The Monitor API answers its health probe slowly.",
        "The infrastructure lane finds the slow route.", None),
    "LuFleetRepositoryGrowth": (
        "Repository storage is growing", "A Fleet repository is using more storage than expected.",
        "The infrastructure lane checks what is driving the growth.", "repo"),
    "LuPaceStale": (
        "Usage pace reading is stale", "The subscription pace reading has not been refreshed recently.",
        "The infrastructure lane restarts the usage reader.", None),
    "MergeQueueStalled": (
        "Merge queue is stuck", "Changes sit in the merge queue without progress.",
        "The CTO finds the blocking change and clears or ejects it.", "repo"),
    "ModelStatisticsMissing": (
        "Model statistics are missing", "The model statistics are missing or have not been refreshed in time.",
        "The infrastructure lane checks the refresh job and restores the statistics.", None),
    "MonitorApiErrors": (
        "Monitor API is returning errors", "Some Monitor API routes are answering with errors.",
        "The infrastructure lane reads the logs and fixes the failing route.", None),
    "MonitorApiSlowRoute": (
        "A Monitor API route is slow", "One Monitor API route takes much longer than it should.",
        "The infrastructure lane profiles and speeds up that route.", None),
    "NonLoopbackListener": (
        "Unexpected open network port", "A service is listening on a network address it should not.",
        "The infrastructure lane stops it and finds out why.", "host"),
    "OffsiteBackupFreshnessUnknown": (
        "Off-site copy age unknown", "The age of the latest off-site copy cannot be determined.",
        "The infrastructure lane restores the check.", ("reason", "host")),
    "OffsiteBackupOverdue": (
        "Off-site copy overdue", "The latest off-site copy of the data is older than allowed.",
        "The infrastructure lane runs the copy and finds the cause.", ("reason", "host")),
    "OffsiteBackupRunFailed": (
        "Off-site copy failed", "The last off-site copy run did not finish.",
        "The infrastructure lane reads its log and repeats it.", ("reason", "host")),
    "OffsitePrimaryCapacityCritical": (
        "Off-site storage is critically full", "The main off-site storage is nearly full.",
        "The operator frees or adds space.", None),
    "OffsitePrimaryCapacityWarning": (
        "Off-site storage is filling up", "The main off-site storage is getting full.",
        "The infrastructure lane plans cleanup before it fills.", None),
    "OffsiteSecondaryCoverageStale": (
        "Second off-site copy is stale", "The second off-site copy is out of date.",
        "The infrastructure lane refreshes it.", None),
    "OomEvidenceUnavailable": (
        "Cannot check for memory kills", "The check for out-of-memory kills could not run.",
        "The infrastructure lane restores the check.", "host"),
    "OomKillUnclassified": (
        "Unexplained out-of-memory kill", "A process was stopped for lack of memory and the cause is not yet known.",
        "The infrastructure lane classifies it.", ("unit", "host")),
    "PRBacklogRising3Days": (
        "Open changes keep piling up", "The number of open changes in a repository has risen for three days.",
        "The CTO reviews what is blocking merges.", "repo"),
    "PRNeedsOwner": (
        "Open change needs an owner", "An open change has no recorded owner.",
        "The CTO assigns someone to take it through review and landing.", "repo"),
    "PROpenOver60m": (
        "Change open over an hour", "A change has stayed open for over an hour without landing.",
        "Its owner pushes it through review or reports the blocker.", "repo"),
    "PageListMissing": (
        "Page list is missing", "The Monitor's list of pages is missing, empty or out of date.",
        "The infrastructure lane checks the job that collects the list and restores it.", None),
    "ProcessReportMissing": (
        "Daily process report is missing", "The daily report on how work is flowing was not produced on time.",
        "The infrastructure lane checks the last run and produces the report.", None),
    "PublicTelemetryEmitOrDropActive": (
        "Public telemetry emission or drops detected", "The telemetry counters show events being emitted or dropped.",
        "The infrastructure lane checks whether the event activity is expected.", None),
    "PublicTelemetryEventsMissing": (
        "Public telemetry events missing", "The expected public telemetry events are missing.",
        "The infrastructure lane checks the event source and restores reporting.", None),
    "PublicTelemetryEventsStale": (
        "Public telemetry events are stale", "Public telemetry events have not been refreshed in time.",
        "The infrastructure lane checks whether the event feed is still updating.", None),
    "PublicTelemetryScrapeDown": (
        "Public telemetry metrics unavailable", "The monitoring system cannot read the public telemetry metrics.",
        "The infrastructure lane restores metrics collection.", None),
    "ReleaseRehearsalFailed": (
        "Release rehearsal failed", "The release rehearsal did not complete successfully.",
        "The release owner checks the failed step and fixes the cause.", None),
    "ReleaseRehearsalMissed": (
        "Release rehearsal missed", "The scheduled release rehearsal did not report in time.",
        "The release owner checks the schedule and runs the rehearsal.", None),
    "RemoteHostDiskAlmostFull": (
        "Remote storage is almost full", "Free storage on a remote machine is running low.",
        "The infrastructure lane checks usage and plans cleanup before it fills.", "host"),
    "RemoteHostDiskCritical": (
        "Remote storage is critically full", "A remote machine is nearly out of free storage.",
        "The infrastructure lane checks what can be cleared safely and frees space.", "host"),
    "RemoteHostListenerEvidenceUnavailable": (
        "Remote port check unavailable", "The remote check for unexpected open network ports produced no result.",
        "The infrastructure lane restores the check.", "host"),
    "RemoteHostLogHeartbeatProbeFailed": (
        "Remote log heartbeat check failed", "The check for a remote logging heartbeat failed.",
        "The infrastructure lane checks the heartbeat probe and its result.", "host"),
    "RemoteHostLogShippingStopped": (
        "Remote log delivery stopped", "Logs from a remote machine are no longer arriving.",
        "The infrastructure lane checks the log sender and restores delivery.", "host"),
    "RemoteHostMemoryPressure": (
        "Remote machine is low on memory", "A remote machine is short of available memory.",
        "The infrastructure lane checks which workloads are using the memory.", "host"),
    "RemoteHostPatchingTelemetryStale": (
        "Remote update report is stale", "The status of remote system updates has not been refreshed in time.",
        "The infrastructure lane checks the update report job and restores it.", "host"),
    "RemoteHostRebootRequired": (
        "Remote machine needs a restart", "A remote machine reports that it needs a restart.",
        "The operator schedules the restart and checks that the machine returns.", "host"),
    "RemoteHostSystemdUnitCrashLooping": (
        "Remote service keeps crashing", "A service on a remote machine is repeatedly restarting.",
        "The infrastructure lane checks the service errors and fixes the cause.", ("unit", "host")),
    "RemoteHostSystemdUnitFailed": (
        "Remote service has failed", "A service on a remote machine stopped with an error.",
        "The infrastructure lane finds the cause and restores the service.", ("unit", "host")),
    "RemoteHostTargetDown": (
        "Remote monitoring target unavailable", "The monitoring system cannot read metrics from a remote target.",
        "The infrastructure lane checks the target and restores the reading.", "host"),
    "RemoteHostUnattendedUpgradeFailed": (
        "Automatic remote update failed", "An automatic system update on a remote machine failed.",
        "The operator checks the failed update and schedules a retry.", "host"),
    "RequiredServiceInactive": (
        "Required service is not running", "A service that must run on every server is stopped or missing on one of them.",
        "The infrastructure lane starts it again and finds out why it stopped.", ("unit", "host")),
    "ReviewRoundsOver2": (
        "Change needs more than two review rounds", "A change has needed more than two review rounds.",
        "The CTO checks whether the brief or the change should be reshaped.", "repo"),
    "ScorecardSourceDown": (
        "Scorecard data unavailable", "The data behind the scorecard cannot be read.",
        "The infrastructure lane restores the source.", "source"),
    "SecretAgeUnknown": (
        "Secret age unknown", "The age of a secret cannot be determined.",
        "The operator checks and restores the secret age record.", "reason"),
    "SecretFileUnsafe": (
        "Secret file needs attention", "A secret file failed its safety check.",
        "The operator checks the file and corrects the unsafe condition.", None),
    "SecretInventoryUntrackedFile": (
        "Secret file missing from inventory", "A secret file has no matching inventory entry.",
        "The operator verifies the file and reconciles the inventory.", None),
    "SecretRetiredStillPresent": (
        "Retired secret still present", "A secret marked retired is still present.",
        "The operator checks that it is no longer needed and removes it.", None),
    "SecretRotationDue": (
        "Secret rotation due soon", "A secret is approaching its rotation deadline.",
        "The operator schedules the rotation.", None),
    "SecretRotationOverdue": (
        "Secret rotation overdue", "A secret is past its rotation deadline.",
        "The operator rotates the secret and updates the record.", None),
    "SecretStalenessSourceDown": (
        "Secret age readings unavailable", "The monitoring system cannot read the secret age reports.",
        "The infrastructure lane restores reporting.", "source"),
    "SecretStalenessTextfileStale": (
        "Secret age report is stale", "The secret age report has not been refreshed in time.",
        "The infrastructure lane checks the report job and restores it.", None),
    "SecurityAlertsOpen": (
        "Security alerts are open", "A repository has open security alerts.",
        "The owning lane fixes or dismisses each with a reason.", "repo"),
    "SecurityAlertsSourceDown": (
        "Security alert data unavailable", "The security alert source could not be read.",
        "The infrastructure lane restores the source.", "repo"),
    "SecurityAlertsTextfileStale": (
        "Security alert report is stale", "The security alert report has not been refreshed recently.",
        "The infrastructure lane restarts the report job.", None),
    "ServiceLogErrorBurst": (
        "Service errors increased suddenly", "A service logged an unusually large number of errors.",
        "The service owner checks the errors and fixes the cause.", ("unit", "host")),
    "ShutDownUnitBecameActive": (
        "A shut-down service restarted", "A service that was turned off on purpose is running again.",
        "The infrastructure lane stops it again and finds what restarted it.", ("unit", "host")),
    "SourcesSelectionVerificationFailed": (
        "Sources data selection check failed", "The selected Sources data failed verification.",
        "The infrastructure lane checks the reported failure and corrects the selection.", ("reason", "source")),
    "SourcesSelectionVerificationMissing": (
        "Sources data selection check missing", "There is no result for the Sources data selection check.",
        "The infrastructure lane runs the selection check and restores reporting.", ("reason", "source")),
    "SourcesSelectionVerificationStale": (
        "Sources data selection check is stale", "The Sources data selection check has not reported in time.",
        "The infrastructure lane checks its schedule and runs it again.", ("reason", "source")),
    "SreWatchTimerMissed": (
        "Reliability check did not run", "The scheduled reliability check missed its run.",
        "The infrastructure lane runs it and fixes the schedule.", None),
    "StalePRsIdleOver24h": (
        "Changes idle for over a day", "Open changes in a repository have seen no activity for over 24 hours.",
        "Their owners continue or close them.", "repo"),
    "StartStandstill": (
        "Start lock is held", "One job holds the start lock and others have waited for it for more than five minutes.",
        "Look at the named task and its program, and end it if it does not move.", None),
    "StartStandstillProbeFailed": (
        "Start standstill readings unavailable", "The check for a standstill gives no reading.",
        "Look at its collector.", None),
    _STATE_ROOT_DISK_GROWTH: (
        "Stored state is growing quickly", "An area used to keep application state is growing faster than expected.",
        "The infrastructure lane checks what is writing the data and whether retention is working.", "host"),
    "StateRootUsageCollectionDown": (
        "State storage readings unavailable", "The monitoring system cannot collect state storage usage.",
        "The infrastructure lane restores usage collection.", "host"),
    "StateRootUsageTelemetryStale": (
        "State storage readings are stale", "State storage usage has not been measured in time.",
        "The infrastructure lane checks the usage collector and restores fresh readings.", "host"),
    "SubscriptionPoolDrainPlanStale": (
        "Pool drain plan no longer applies",
        "This pool's drain plan entry is bound to a different reset than the meter shows, is unreadable or past its deadline, or the reset tolerance setting is invalid, so the entry does not steer the pool.",
        "The CTO rebinds or removes the entry, or fixes the reset tolerance setting.", "pool"),
    "SubscriptionPoolMetricsMissing": (
        "Subscription readings missing", "No subscription capacity readings are being published.",
        "The infrastructure lane restores the reader.", None),
    "SubscriptionPoolRunsOutBeforeReset": (
        "Subscription pool will run out early", "At the current pace this pool's allowance ends before it resets.",
        "New work is routed to other pools until the pool resets.", "pool"),
    "SubscriptionPoolStatusUnknown": (
        "Subscription pool state unknown", "The capacity state of a pool cannot be read.",
        "The infrastructure lane restores the reading.", "pool"),
    "SystemdUnitCrashLooping": (
        "A service keeps crashing", "A background service restarts again and again.",
        "The infrastructure lane reads its log and fixes the cause.", ("unit", "host")),
    "SystemdUnitFailed": (
        "A service has failed", "A background service stopped with an error.",
        "The infrastructure lane restarts it and finds the cause.", ("unit", "host")),
    "T3CentreAlarmsProbeFailed": (
        "T3 Code alarm readings missing",
        "The alarm collector has stopped reporting, so we cannot tell whether T3 Code is healthy.",
        "Check the collector and confirm that fresh readings arrive.", None),
    "T3CentreBindingMismatch": (
        "T3 Code release mismatch", "The T3 Code binding points to a different release from the one installed.",
        "Compare the binding with the installed release and correct the mismatch.", None),
    "T3CentreConnectDown": (
        "T3 Code link is down", "The link for the phone and Mac is enabled but has been down for fifteen minutes.",
        "Check the T3 Connect status and restore the link.", None),
    "T3CentreFrequentRestarts": (
        "T3 Code keeps restarting", "T3 Code has restarted more than three times in the past hour.",
        "Check the service log for the cause of the restarts.", None),
    "T3CentreMemoryHigh": (
        "T3 Code memory use is high", "T3 Code has used more than 80% of its memory limit for two minutes.",
        "Check which tasks are using the most memory.", None),
    "T3CentreUnresponsive": (
        "T3 Code is not responding",
        "The service is running, but T3 Code has not answered at its local address for five minutes.",
        "Check the service log and try the local address again.", None),
    "T3CentreWorktreesOverBudget": (
        "T3 Code working copies over budget",
        "The working copies exceed the size warning threshold or there are more than ten of them.",
        "Check the size and number of working copies and identify any that are no longer in use.", None),
    "TeacherApiProbeDown": (
        "Teacher API is not answering", "The teacher API failed its health probe.",
        "The infrastructure lane restarts it.", None),
    "TeacherApiScrapeDown": (
        "Teacher API metrics missing", "The teacher API metrics cannot be read.",
        "The infrastructure lane restores the reading.", None),
    "TempHygieneStale": (
        "Temporary storage check is stale", "The temporary storage check has not reported in time.",
        "The infrastructure lane checks the cleanup job and restores reporting.", "host"),
    "TempHygieneUnreadable": (
        "Temporary storage check unreadable", "The temporary storage check could not be read.",
        "The infrastructure lane checks the report and restores access to it.", "host"),
    "TempRootBytesHigh": (
        "Temporary storage use is high", "Temporary data is taking up more space than allowed.",
        "The infrastructure lane finds what is using the space and clears expired temporary data.", "host"),
    "TempoDiskUsageOverBudget": (
        "Trace storage over budget", "Stored traces take up more space than planned.",
        "The infrastructure lane finds the largest sender and checks that old traces are removed.", None),
    "TempoScrapeDown": (
        "Trace storage metrics missing", "The trace storage metrics cannot be read.",
        "The infrastructure lane checks the service and restores the reading.", None),
    "ThroughputReportMissing": (
        "Throughput report is missing", "The scheduled throughput report did not run or produced no result.",
        "The infrastructure lane checks the last run and produces the report.", None),
    "ThroughputReportTimerMissed": (
        "Throughput report did not run", "The scheduled throughput report missed its run.",
        "The infrastructure lane runs it and fixes the schedule.", None),
    "TokenDataStale": (
        "Token usage readings are stale", "Token usage data has not been updated in time.",
        "The infrastructure lane checks the usage collector and restores reporting.", None),
    "TokenWasteShareHigh": (
        "Token waste is high", "A larger than expected share of tokens is counted as waste.",
        "The CTO checks which work is driving the waste and addresses the cause.", None),
    "ToolReadinessMissing": (
        "Tool readiness result is missing", "The daily check that agent tools are ready for work has no current result.",
        "The infrastructure lane checks the last run and repeats the check.", None),
    "TraceArrivalStalled": (
        "Traces have stopped arriving", "No trace arrived for an hour while agents were working.",
        "The infrastructure lane checks the collector and the sender.", None),
    "UsageCacheStale": (
        "Usage data is stale", "The cached subscription usage data has not been refreshed recently.",
        "The infrastructure lane restarts the usage reader.", None),
    "UsageFleetAvailabilityLow": (
        "Fleet capacity is low", "Too little agent capacity is available across the fleet.",
        "The CTO checks which pools can take work and adjusts dispatches.", None),
    "UsagePoolExpiringUnspent": (
        "Pool allowance may go unused", "This pool is on course to reset with allowance left over.",
        "Informational: more work can be routed to it.", "pool"),
    "UsagePoolLowBeforeReset": (
        "Pool allowance is low", "This pool has little allowance left and is not due to reset soon.",
        "New work is routed to other pools until it recovers.", "pool"),
    "UsagePoolReadingStale": (
        "Pool reading is stale", "A pool's usage reading has not been refreshed recently.",
        "The infrastructure lane restarts the usage reader.", "pool"),
    "UsagePoolRestored": (
        "Pool allowance is back", "This pool had run low and has recovered.",
        "Informational: no action needed; it is available for work again.", "pool"),
}


def alert_owner(alertname: str) -> str | None:
    """Return the Fleet area that owns ``alertname`` from ``alert_owners.yaml``, or ``None``."""
    owners = load_config_data("alert_owners.yaml").get("owners")
    owner = owners.get(alertname) if isinstance(owners, Mapping) else None
    return owner if isinstance(owner, str) and owner else None


def alert_copy(alertname: str) -> dict[str, str | None] | None:
    """Return public title, meaning, next_step, and owner area for a known alert."""
    entry = _ALERT_TEXT.get(alertname)
    if entry is None:
        return None
    return {"alertname": alertname, "title": entry[0], "meaning": entry[1], "next_step": entry[2],
            "owner": alert_owner(alertname)}


# Fixed sets for pool, cli and incident subjects; host, source, unit, category and reason come from alert_owners.yaml.
_POOL_LABELS = {
    **{pool_id: name for name, pool_id in POOL_IDS.items()},
    "claude-a": "Claude a", "claude-b": "Claude b", "codex-a": "Codex a", "codex-b": "Codex b",
    "grok-cursor": "Grok bot", "agy": "AGY", "codex": "Codex",
}
_CLI_LABELS = {
    "agy": "AGY", "claude": "Claude", "codex": "Codex", "codexbar": "CodexBar",
    "cursor-agent": "Cursor agent", "grok": "Grok", "opencode": "OpenCode",
}
_SEVERITY_RANK = {"critical": 4, "warning": 3, "info": 2, "none": 1, "unknown": 0}
_EXPORTER_LABELS = frozenset({"instance", "job", "severity"})
_PRIVATE_REPO_SUBJECT = "a private repository"
_UNCONFIRMED_REPO_SUBJECT = "a repository (visibility not confirmed yet)"
_UNLISTED_SUBJECT: dict[str, str] = {
    "repo": "a repository (name not listed)",
    "host": "a server (name not listed)",
    "unit": "a service (name not listed)",
    "source": "a source (name not listed)",
    "category": "a storage category (name not listed)",
    "reason": "a reason (name not listed)",
    "pool": "a subscription pool (name not listed)",
    "cli": "a tool (name not listed)",
    "incident": "an alert (name not listed)",
}
_SAFE_REPO_FALLBACKS = frozenset({
    _PRIVATE_REPO_SUBJECT,
    _UNCONFIRMED_REPO_SUBJECT,
    _UNLISTED_SUBJECT["repo"],
})
_UNIT_PROMQL_MATCHER = re.compile(
    r"""\b(name|unit)\s*(=~|=)\s*(?:"((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)'|`([^`]*)`)"""
)
_REGEX_UNESCAPED_META = re.compile(r"(?<!\\)[.*+?\[\]{}()^$]")


def _confirmed_public(ctx: MonitorContext | None) -> frozenset[tuple[str, str]]:
    """Reuse the existing public-visibility authority; without context nothing is confirmed."""
    if (pairs := telemetry_reader.confirmed_public_pairs()) is not None:
        return pairs
    return frozenset() if ctx is None else git_hygiene_router.confirmed_public_by_key(ctx)


def _is_repo_alert(alertname: object) -> bool:
    entry = _ALERT_TEXT.get(alertname) if isinstance(alertname, str) else None
    if entry is None or entry[3] is None:
        return False
    return entry[3] == "repo" or (isinstance(entry[3], tuple) and "repo" in entry[3])


def _confirmed_public_repo_names(confirmed: frozenset[tuple[str, str]]) -> frozenset[str]:
    """Current public display names for repositories in ``confirmed`` that still pass registry visibility."""
    if not confirmed:
        return frozenset()
    try:
        repos = git_hygiene_router.load_fleet_repos()
    except FleetRepoError:
        return frozenset()
    projects = api_config.monitor_projects()
    names: set[str] = set()
    for key, _slug in confirmed:
        repo = repos.get(key)
        if repo is None or key in projects.hidden or not git_hygiene_router.registry_public(repo):
            continue
        names.add(projects.named[key].name if key in projects.named else repo.local_name)
    return frozenset(names)


def redact_unconfirmed_alert_repos(payload: dict[str, Any], confirmed: frozenset[tuple[str, str]]) -> bool:
    """Mask any repository subject in ``payload`` whose name is not currently confirmed public."""
    rows = payload.get("alerts")
    if not isinstance(rows, list):
        return False
    allowed = _confirmed_public_repo_names(confirmed)
    changed = False
    for row in rows:
        if not isinstance(row, dict) or not _is_repo_alert(row.get("alertname")):
            continue
        subject = row.get("subject")
        if isinstance(subject, str) and subject not in _SAFE_REPO_FALLBACKS and subject not in allowed:
            row["subject"] = _UNCONFIRMED_REPO_SUBJECT
            changed = True
    return changed


def _project_alerts(reading: dict[str, Any], confirmed: frozenset[tuple[str, str]]) -> dict[str, Any]:
    """Return a copy of ``reading`` whose repository subjects obey ``confirmed`` right now."""
    rows = reading.get("alerts")
    copied = {**reading, "alerts": [dict(row) if isinstance(row, dict) else row for row in rows]} if isinstance(rows, list) else dict(reading)
    redact_unconfirmed_alert_repos(copied, confirmed)
    return copied


def _unit_stem(name: str) -> str:
    """Strip one trailing ``.service`` or ``.timer`` suffix so both forms share one rule."""
    for suffix in (".service", ".timer"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _packaged_systemd_units() -> dict[str, str]:
    """Unit names shipped inside ``lu_machinery/packaging/systemd/`` (unit files and loopback Requires=)."""
    units: dict[str, str] = {}
    try:
        unit_dir = machinery_path("packaging/systemd")
    except (OSError, ValueError):
        return units
    if not unit_dir.is_dir():
        return units
    for pattern in ("*.service", "*.timer"):
        for path in sorted(unit_dir.glob(pattern)):
            if stem := _unit_stem(path.name):
                units[stem] = stem
    for path in sorted(unit_dir.glob("*.target")):
        units[path.name] = path.name
    target = unit_dir / "learn-ukrainian-loopback.target"
    if target.is_file():
        with contextlib.suppress(OSError):
            for line in target.read_text(encoding="utf-8").splitlines():
                if line.startswith("Requires="):
                    for token in line.partition("=")[2].split():
                        stem = _unit_stem(token)
                        if stem and stem != token:
                            units[stem] = stem
    return units


def _is_single_group(pattern: str) -> bool:
    """True when ``pattern`` has no top-level ``|`` outside parentheses."""
    depth = 0
    for ch in pattern:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
        elif ch == "|" and depth == 0:
            return False
    return depth == 0


def _decode_promql_matcher(match: re.Match[str]) -> tuple[str, str, str]:
    label, op = match.group(1), match.group(2)
    if (double := match.group(3)) is not None:
        return label, op, double.replace(r"\"", '"').replace("\\\\", "\\")
    if (single := match.group(4)) is not None:
        return label, op, single.replace(r"\'", "'").replace("\\\\", "\\")
    return label, op, match.group(5)


def _extract_rule_units(rule: Mapping[str, Any], *, context: str) -> tuple[set[str], list[str]]:
    """Extract unit names from one Prometheus alert rule; ignore recording rules and report malformed fields."""
    found: set[str] = set()
    errors: list[str] = []
    if "alert" not in rule:
        if "record" in rule:
            return found, errors
        return found, [f"{context}: missing 'alert' or 'record'"]
    if not isinstance(rule["alert"], str) or not rule["alert"].strip():
        errors.append(f"{context}: 'alert' must be a non-empty string")
    labels = rule.get("labels")
    if labels is not None:
        if not isinstance(labels, Mapping):
            errors.append(f"{context}: 'labels' must be a mapping")
        elif "unit" in labels:
            raw_unit = labels["unit"]
            if not isinstance(raw_unit, str) or not raw_unit.strip():
                errors.append(f"{context}: 'labels.unit' must be a non-empty string")
            elif "{{" not in raw_unit:
                found.add(_unit_stem(raw_unit.strip()))
    expr = rule.get("expr")
    if not isinstance(expr, str) or not expr.strip():
        errors.append(f"{context}: 'expr' must be a non-empty string")
        return found, errors
    for match in _UNIT_PROMQL_MATCHER.finditer(expr):
        label, op, raw = _decode_promql_matcher(match)
        if op == "=":
            cleaned = raw.strip()
            if cleaned and (label == "unit" or cleaned.endswith((".service", ".timer", ".target"))):
                found.add(_unit_stem(cleaned))
            continue
        pat = raw.strip()
        if pat.startswith("^"):
            pat = pat[1:]
        if pat.endswith("$"):
            pat = pat[:-1]
        has_unit_suffix = False
        for suffix in (
            r"\.(service|timer)", r"\.(?:service|timer)",
            r"\.(timer|service)", r"\.(?:timer|service)",
            r"\.service", r"\.timer", r"\.target",
        ):
            if pat.endswith(suffix) and _is_single_group(pat[: -len(suffix)]):
                pat = pat[: -len(suffix)]
                has_unit_suffix = True
                break
        if pat.startswith("(?:") and pat.endswith(")") and _is_single_group(pat):
            pat = pat[3:-1]
        elif pat.startswith("(") and pat.endswith(")") and _is_single_group(pat):
            pat = pat[1:-1]
        for branch in pat.split("|"):
            raw_branch = branch.strip()
            if not raw_branch or _REGEX_UNESCAPED_META.search(raw_branch):
                continue
            token = raw_branch.replace(r"\.", ".")
            if label == "name" and not has_unit_suffix and not token.endswith((".service", ".timer", ".target")):
                continue
            if stem := _unit_stem(token):
                found.add(stem)
    return found, errors


def missing_alert_units(
    *,
    rule_files: Sequence[Path] = (),
    systemd_dirs: Sequence[Path] = (),
    cfg: Mapping[str, Any] | None = None,
) -> tuple[list[str], list[str]]:
    """Return ``(missing_units, unreadable_inputs)`` for units named in systemd dirs or Prometheus alert rule files."""
    allowed = set(_alert_subject_tables(load_config_data("alert_owners.yaml") if cfg is None else cfg)[0]["unit"])
    referenced: set[str] = set()
    unreadable: list[str] = []
    for unit_dir in systemd_dirs:
        if not unit_dir.is_dir():
            unreadable.append(f"systemd_dir:{unit_dir}: directory not found")
            continue
        try:
            for pattern in ("*.service", "*.timer"):
                for path in sorted(unit_dir.glob(pattern)):
                    if stem := _unit_stem(path.name):
                        referenced.add(stem)
            for path in sorted(unit_dir.glob("*.target")):
                referenced.add(path.name)
        except OSError as exc:
            unreadable.append(f"systemd_dir:{unit_dir}: {exc}")
    for rule_file in rule_files:
        try:
            doc = yaml.safe_load(rule_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError) as exc:
            unreadable.append(f"rule_file:{rule_file.name}: {exc}")
            continue
        if not isinstance(doc, Mapping) or not isinstance(doc.get("groups"), list):
            unreadable.append(f"rule_file:{rule_file.name}: missing top-level 'groups' list")
            continue
        for idx, group in enumerate(doc["groups"]):
            if not isinstance(group, Mapping) or not isinstance(group.get("rules"), list):
                unreadable.append(f"rule_file:{rule_file.name}: groups[{idx}] missing 'rules' list")
                continue
            for r_idx, rule in enumerate(group["rules"]):
                context = f"rule_file:{rule_file.name}: groups[{idx}].rules[{r_idx}]"
                if not isinstance(rule, Mapping):
                    unreadable.append(f"{context}: rule entry must be a mapping")
                    continue
                units, rule_errors = _extract_rule_units(rule, context=context)
                referenced.update(units)
                unreadable.extend(rule_errors)
    return sorted(referenced - allowed), unreadable


def _alert_subject_tables(cfg: Mapping[str, Any]) -> tuple[dict[str, dict[str, str]], dict[str, FleetRepo], api_config.MonitorProjects]:
    raw = cfg.get("subjects")
    subjects: dict[str, dict[str, str]] = {
        "pool": _POOL_LABELS, "cli": _CLI_LABELS,
        "incident": {name: entry[0] for name, entry in _ALERT_TEXT.items()},
        **{k: dict(raw.get(k) or {}) if isinstance(raw, Mapping) else {} for k in ("host", "source", "unit", "category", "reason")},
    }
    host_map = {k: v for k, v in subjects["host"].items() if isinstance(v, str) and opaque_host_id(v)}
    host_map.update({k: v for alias, v in parse_host_id_map().items() for k in (alias, v)})
    host_map.update({name: name for name in (PRODUCTION_LINUX_HOST_ID, *_INCIDENT_SERVERS, placement.MAIN)})
    with contextlib.suppress(placement.PlacementError):
        host_map.update({s: s for s in placement.PlacementConfiguration.load().servers if opaque_host_id(s)})
    subjects["host"] = host_map
    unit_map = _packaged_systemd_units()
    unit_map.update({
        stem: v
        for k, v in subjects["unit"].items()
        if isinstance(k, str) and isinstance(v, str) and (stem := _unit_stem(k))
    })
    subjects["unit"] = unit_map
    for reason in disk_census.REASONS:
        if reason != disk_census.REASON_NONE:
            subjects["reason"].setdefault(reason, reason.replace("_", " "))
    repo_index: dict[str, FleetRepo] = {}
    with contextlib.suppress(FleetRepoError):
        for repo in git_hygiene_router.load_fleet_repos().values():
            for alias in (repo.key, repo.local_name, *repo.slugs):
                repo_index[alias] = repo
    return subjects, repo_index, api_config.monitor_projects()


def _resolve_subject(
    labels: Mapping[str, Any], subject_kind: str | tuple[str, ...] | None, *,
    subjects: Mapping[str, Mapping[str, str]], repo_index: Mapping[str, FleetRepo],
    projects: api_config.MonitorProjects, confirmed_keys: frozenset[str],
) -> tuple[str | None, tuple[tuple[str, str], ...], frozenset[str]]:
    """Extract allow-listed subject text, canonical dedup parts, and resolved label names.

    Unlisted or unconfirmed label values are never echoed: a generic kind label is shown instead
    (never claiming "private" unless the repository registry marks it private), and unlisted
    labels stay out of ``resolved_labels`` so distinct unlisted causes do not collapse.
    """
    if subject_kind is None:
        return None, (), frozenset()
    primary: tuple[str, str, str] | None = None
    unlisted_primary: str | None = None
    host_part: tuple[str, str] | None = None
    unlisted_host: str | None = None
    resolved_labels: set[str] = set()
    for kind in ((subject_kind,) if isinstance(subject_kind, str) else subject_kind):
        raw = labels.get("host") if kind == "host" and "host" in labels else labels.get("server" if kind == "host" else kind)
        if not isinstance(raw, str) or not raw.strip():
            continue
        key: str | None = None
        val: str | None = None
        if kind == "repo":
            if (repo := repo_index.get(raw)) is not None:
                key = repo.key
                if not git_hygiene_router.registry_public(repo):
                    val = _PRIVATE_REPO_SUBJECT
                elif repo.key in projects.hidden:
                    val = _UNLISTED_SUBJECT["repo"]
                elif repo.key in confirmed_keys:
                    val = projects.named[repo.key].name if repo.key in projects.named else repo.local_name
                else:
                    val = _UNCONFIRMED_REPO_SUBJECT
        elif kind == "unit":
            stem = _unit_stem(raw)
            val = subjects.get("unit", {}).get(stem)
            key = stem if val is not None else None
        elif kind == "incident":
            val = subjects.get("incident", {}).get(raw)
            key = raw if val is not None else None
        else:
            key = val = subjects.get(kind, {}).get(raw)
        if val is None or key is None:
            if kind == "host":
                if unlisted_host is None:
                    unlisted_host = _UNLISTED_SUBJECT["host"]
            elif unlisted_primary is None:
                unlisted_primary = _UNLISTED_SUBJECT.get(kind)
            continue
        if kind == "host":
            host_part = (key, val)
            resolved_labels.update(("host", "server"))
            # Prometheus honor_labels:false renames a colliding metric host label to exported_host;
            # ignore it in dedup unless it explicitly names a different known server.
            exported = labels.get("exported_host")
            exported_mapped = subjects.get("host", {}).get(exported) if isinstance(exported, str) else None
            if exported is None or (isinstance(exported, str) and (exported_mapped is None or exported_mapped == key)):
                resolved_labels.add("exported_host")
        elif primary is None:
            primary = (kind, key, val)
            resolved_labels.add(kind)
    names = frozenset(resolved_labels)
    subject_keys = tuple(
        part
        for part in ((primary[0], primary[1]) if primary is not None else None,
                     ("host", host_part[0]) if host_part is not None else None)
        if part is not None
    )
    primary_text = primary[2] if primary is not None else unlisted_primary
    host_text = host_part[1] if host_part is not None else unlisted_host
    if primary_text is not None and host_text is not None:
        return f"{primary_text} on {host_text}", subject_keys, names
    if primary_text is not None:
        return primary_text, subject_keys, names
    return (host_text, subject_keys, names) if host_text is not None else (None, subject_keys, names)


def _start_key(starts_at: str | None) -> datetime:
    """Chronological sort key for a normalised start time; a missing one sorts last.

    The serialised form drops the fraction for whole seconds, so comparing the strings
    would put ``…:00.5Z`` before ``…:00Z``. A date-only value parses as a naive midnight,
    so it is read as UTC: aware and naive keys never meet in one comparison.
    """
    if starts_at is None:
        return datetime.max.replace(tzinfo=UTC)
    moment = datetime.fromisoformat(starts_at.replace("Z", "+00:00"))
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _alerts_reading() -> dict:
    """Read firing alerts from the loopback Alertmanager and keep only allow-listed fields.

    Labels such as ``instance`` and ``job`` and the generator URL name hosts and
    scrape targets, so they never leave this function. Callers bind repository
    visibility via ``telemetry_reader.public_visibility`` so zero-argument test
    seams keep working.
    """
    observed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    try:
        connection = http.client.HTTPConnection(ALERTMANAGER_HOST, ALERTMANAGER_PORT, timeout=ALERTS_TIMEOUT_S)
        try:
            connection.request("GET", ALERTMANAGER_ALERTS_PATH, headers={"Accept": "application/json"})
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError(f"HTTP {response.status}")
            raw = json_depth.loads(response.read(2_000_000), max_depth=512)
        finally:
            connection.close()
    except (OSError, ValueError, http.client.HTTPException) as exc:
        logger.warning("alertmanager read failed: %s", type(exc).__name__)
        return {"status": "unknown", "reason_code": "alertmanager_unreachable", "observed_at": observed_at,
                "heartbeat": None, "alerts": []}
    if not isinstance(raw, list):
        return {"status": "unknown", "reason_code": "alertmanager_invalid_response", "observed_at": observed_at,
                "heartbeat": None, "alerts": []}
    confirmed_keys = frozenset(k for k, _ in (telemetry_reader.confirmed_public_pairs() or frozenset()))
    cfg = load_config_data("alert_owners.yaml")
    subjects, repo_index, projects = _alert_subject_tables(cfg)
    owners = cfg.get("owners") if isinstance(cfg.get("owners"), Mapping) else {}
    deduped: dict[tuple[str, tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]], dict] = {}
    heartbeat = False
    for item in raw:
        labels = item.get("labels") if isinstance(item, dict) else None
        status = item.get("status") if isinstance(item, dict) else None
        state = status.get("state") if isinstance(status, dict) else None
        annotations = item.get("annotations", {}) if isinstance(item, dict) else None
        # A malformed item means the reading cannot be trusted as a whole: an
        # "ok" reading with a dropped alert would show "Nothing firing".
        if (
            not isinstance(labels, dict)
            or not isinstance(labels.get("alertname"), str)
            or not isinstance(state, str)
            or state not in ALERT_STATES
            or not isinstance(annotations, dict)
        ):
            return {"status": "unknown", "reason_code": "alertmanager_invalid_response", "observed_at": observed_at,
                    "heartbeat": None, "alerts": []}
        if state != "active":
            continue
        raw_alertname = labels["alertname"]
        if raw_alertname in HEARTBEAT_ALERTNAMES:
            heartbeat = True
            continue
        normalized = _STATE_ROOT_DISK_GROWTH if raw_alertname.startswith(_STATE_ROOT_DISK_GROWTH) else raw_alertname
        alertname = panel_values.choice(normalized, _ALERT_TEXT, "UnrecognizedAlert")
        title, meaning, next_step, subject_kind = _ALERT_TEXT.get(alertname, (None, None, None, None))
        subject, subject_keys, resolved_labels = _resolve_subject(
            labels, subject_kind, subjects=subjects, repo_index=repo_index,
            projects=projects, confirmed_keys=confirmed_keys,
        )
        raw_owner = owners.get(alertname)
        owner = raw_owner if isinstance(raw_owner, str) and raw_owner else None
        severity = panel_values.choice(labels.get("severity"), {"critical", "warning", "info", "none"}, "unknown")
        starts_at = panel_values.timestamp(item.get("startsAt"))
        # Keep every non-exporter distinguishing label in the server-side dedup key (never echoed).
        extra_labels = tuple(
            (str(k), v if isinstance(v, str) else repr(v))
            for k, v in sorted(labels.items())
            if k not in _EXPORTER_LABELS and k not in resolved_labels
        )
        dedup_key = (raw_alertname, subject_keys, extra_labels)
        existing = deduped.get(dedup_key)
        if existing is not None:
            if _SEVERITY_RANK[severity] > _SEVERITY_RANK[existing["severity"]]:
                existing["severity"] = severity
            if _start_key(starts_at) < _start_key(existing["starts_at"]):
                existing["starts_at"] = starts_at
            continue
        deduped[dedup_key] = {
            "alertname": alertname,
            "title": title,
            "meaning": meaning,
            "next_step": next_step,
            "subject": subject,
            "owner": owner,
            "severity": severity,
            "starts_at": starts_at,
        }
    alerts = list(deduped.values())
    # Problems first (critical, then the rest), then information; oldest first within each.
    alerts.sort(key=lambda row: (row["severity"] == "info", row["severity"] != "critical", _start_key(row["starts_at"])))
    return {"status": "ok", "reason_code": None, "observed_at": observed_at, "heartbeat": heartbeat, "alerts": alerts}


def _read_alerts_with_visibility(confirmed: frozenset[tuple[str, str]]) -> dict:
    with telemetry_reader.public_visibility(confirmed):
        return _alerts_reading()


def _alerts_cache_read(ctx: MonitorContext, confirmed: frozenset[tuple[str, str]]) -> dict:
    key = ctx_scoped_ttl_key(ctx, "ops", "alerts")
    return cache_get_or_compute(key, ALERTS_TTL_S, lambda: _read_alerts_with_visibility(confirmed))


@router.get("/v1/alerts")
async def firing_alerts(ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Alerts firing now in the loopback Alertmanager, allow-listed fields only.

    ``status`` is ``unknown`` with a ``reason`` when Alertmanager cannot be read,
    so an outage never reads as "nothing firing".
    """
    confirmed = _confirmed_public(ctx)
    if telemetry_reader.confirmed_public_pairs() is not None:
        reading = await asyncio.to_thread(_read_alerts_with_visibility, confirmed)
    else:
        reading = await asyncio.to_thread(_alerts_cache_read, ctx, confirmed)
    # Re-project against live visibility after reading so an in-flight read never outlives a revocation.
    reading = _project_alerts(reading, _confirmed_public(ctx))
    # The bound travels in the body too, so a reader that loses the headers still judges the age.
    payload = {**reading, "stale_after_s": ALERTS_STALE_AFTER_S}
    return JSONResponse(content=payload, headers=panel_values.snapshot_headers(
        panel_values.observation_age_s(payload.get("observed_at")), ALERTS_STALE_AFTER_S,
        unavailable=payload.get("status") != "ok",
    ))


def warm_alerts(ctx: MonitorContext) -> None:
    """Keep the alerts reading current without a page open: one loopback read per TTL at most."""
    _alerts_cache_read(ctx, _confirmed_public(ctx))


def stored_alerts(ctx: MonitorContext) -> dict | None:
    """The last alerts reading, projected against current public visibility; None before the first."""
    stored = cache_get_stored(ctx_scoped_ttl_key(ctx, "ops", "alerts"))
    return _project_alerts(stored[0], _confirmed_public(ctx)) if stored is not None and isinstance(stored[0], dict) else None


# The host Prometheus, also loopback only. It scrapes every server's node exporter,
# whose textfile collector serves the disk census series (hygiene.disk_census).
PROMETHEUS_HOST = "127.0.0.1"
PROMETHEUS_PORT = 9090
PROMETHEUS_TIMEOUT_S = 5.0
DISK_SCHEMA = "ops-disk-census.v1"
DISK_TTL_S = 60.0
# Display bound of the reading: the cache, the 30 s page cycle and the HTTP budget.
DISK_STALE_AFTER_S = 120.0
# A server's census runs hourly; three missed runs make its figures stale.
DISK_CENSUS_STALE_AFTER_S = 3 * 3600.0
_DISK_CURRENT_QUERY = '{__name__=~"lu_disk_census_.+"}'
_DISK_WEEK_AGO_QUERY = "lu_disk_census_category_bytes offset 7d"
# Node exporters (one per server) that serve no census: servers whose census is unknown.
_DISK_UNREPORTED_QUERY = "count(node_uname_info unless on(instance, job) lu_disk_census_last_run_timestamp_seconds)"
_DISK_SERVER_METRICS = frozenset({"lu_disk_census_run_duration_seconds", "lu_disk_census_last_run_timestamp_seconds"})
_DISK_FILESYSTEM_METRICS = frozenset({
    "lu_disk_census_filesystem_size_bytes", "lu_disk_census_filesystem_used_bytes",
    "lu_disk_census_filesystem_unmeasured_bytes", "lu_disk_census_filesystem_unreadable_dirs",
    "lu_disk_census_filesystem_complete",
})
_DISK_CATEGORY_METRICS = frozenset({
    "lu_disk_census_category_bytes", "lu_disk_census_category_items",
    "lu_disk_census_category_oldest_item_age_seconds", "lu_disk_census_category_retention_seconds",
    "lu_disk_census_category_over_limit_bytes", "lu_disk_census_category_complete",
})


# Year 9999: a larger census time cannot be a real run and would overflow the date conversion.
_MAX_EPOCH_S = 253402300799.0


# Flags are 0 or 1; the unmeasured remainder may be negative (a double count); every other figure is a size.
_DISK_BINARY_METRICS = frozenset({"lu_disk_census_category_complete", "lu_disk_census_filesystem_complete"})
_DISK_SIGNED_METRICS = frozenset({"lu_disk_census_filesystem_unmeasured_bytes"})
# No census figure exceeds 2^64 (bytes, items, seconds); byte figures are whole, so every share stays finite.
_DISK_MAX_FIGURE = float(2**64)


class _InvalidSeries(ValueError):
    """A census series whose name, labels or value cannot be served as given."""


def _prometheus_vector(query: str) -> list[dict]:
    """One instant query against the loopback Prometheus; its result vector, raising on any malformed reply."""
    connection = http.client.HTTPConnection(PROMETHEUS_HOST, PROMETHEUS_PORT, timeout=PROMETHEUS_TIMEOUT_S)
    try:
        connection.request("GET", "/api/v1/query?" + urllib.parse.urlencode({"query": query}),
                           headers={"Accept": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"HTTP {response.status}")
        raw = json_depth.loads(response.read(4_000_000), max_depth=16)
    finally:
        connection.close()
    data = raw.get("data") if isinstance(raw, dict) and raw.get("status") == "success" else None
    if not isinstance(data, dict) or data.get("resultType") != "vector" or not isinstance(data.get("result"), list):
        raise ValueError("not an instant vector")
    return list(data["result"])


def _series(item: object) -> tuple[str, dict[str, str], float]:
    """Name, census labels and value of one vector element; anything else about it is dropped."""
    metric = item.get("metric") if isinstance(item, dict) else None
    value = item.get("value") if isinstance(item, dict) else None
    if not isinstance(metric, dict) or not isinstance(value, list) or len(value) != 2 or not isinstance(value[1], str):
        raise _InvalidSeries("malformed element")
    try:
        number = float(value[1])
    except ValueError:
        raise _InvalidSeries("value") from None
    if not math.isfinite(number):
        raise _InvalidSeries("value")
    server = metric.get("server")
    if not isinstance(server, str) or not opaque_host_id(server):
        raise _InvalidSeries("server")
    labels = {"server": server}
    for key in ("filesystem", "category"):
        if key in metric:
            if not isinstance(metric[key], str) or not disk_census.NAME_PATTERN.fullmatch(metric[key]):
                raise _InvalidSeries(key)
            labels[key] = metric[key]
    name = str(metric.get("__name__", ""))
    if "reason" in metric:
        if name != "lu_disk_census_filesystem_complete" or metric["reason"] not in disk_census.REASONS:
            raise _InvalidSeries("reason")
        labels["reason"] = metric["reason"]
    elif name == "lu_disk_census_filesystem_complete":
        raise _InvalidSeries("reason")
    _check_value(name, labels, number)
    return name, labels, number


def _check_value(name: str, labels: dict[str, str], value: float) -> None:
    """Each census metric's own value contract: binary flags, a reason that agrees with its flag, no negative size."""
    if name in _DISK_BINARY_METRICS:
        if value not in (0.0, 1.0):
            raise _InvalidSeries("flag value")
        if name == "lu_disk_census_filesystem_complete" and (value == 1.0) != (labels.get("reason") == "none"):
            raise _InvalidSeries("flag and reason disagree")
    elif name == "lu_disk_census_last_run_timestamp_seconds":
        if not 0 <= value <= _MAX_EPOCH_S:
            raise _InvalidSeries("last run time")
    else:
        if name not in _DISK_SIGNED_METRICS and value < 0:
            raise _InvalidSeries("negative value")
        if abs(value) > _DISK_MAX_FIGURE or (name.endswith("_bytes") and not value.is_integer()):
            raise _InvalidSeries("value out of range")


def _disk_servers(current: list[dict], week_ago: list[dict], *, now: float) -> dict[str, dict]:
    """Fold census series into ``server -> filesystem -> category``; a duplicate or misplaced series is refused."""
    servers: dict[str, dict] = {}
    seen: set[tuple] = set()
    for item in current:
        name, labels, value = _series(item)
        key = (name, labels["server"], labels.get("filesystem"), labels.get("category"))
        if key in seen:
            raise _InvalidSeries("duplicate")  # two exporters report one server
        seen.add(key)
        server = servers.setdefault(labels["server"], {"run": {}, "filesystems": {}})
        if name in _DISK_SERVER_METRICS and "filesystem" not in labels and "category" not in labels:
            server["run"][name] = value
        elif name in _DISK_FILESYSTEM_METRICS and "filesystem" in labels and "category" not in labels:
            fs = server["filesystems"].setdefault(labels["filesystem"], {"values": {}, "categories": {}})
            fs["values"][name] = value
            if name == "lu_disk_census_filesystem_complete":
                fs["reason"] = labels["reason"]
        elif name in _DISK_CATEGORY_METRICS and "filesystem" in labels and "category" in labels:
            fs = server["filesystems"].setdefault(labels["filesystem"], {"values": {}, "categories": {}})
            fs["categories"].setdefault(labels["category"], {})[name] = value
        else:
            raise _InvalidSeries("unexpected series")
    previous: dict[tuple[str, str, str], float] = {}
    for item in week_ago:
        name, labels, value = _series(item)
        if name != "lu_disk_census_category_bytes" or "filesystem" not in labels or "category" not in labels:
            raise _InvalidSeries("week-ago series")
        old_key = (labels["server"], labels["filesystem"], labels["category"])
        if old_key in previous:
            raise _InvalidSeries("duplicate week-ago series")  # two exporters reported one server then
        previous[old_key] = value
    return {server: _shape_disk_server(server, row, previous, now=now) for server, row in servers.items()}


def _int(value: float | None) -> int | None:
    return None if value is None else round(value)


def _check_snapshot(row: dict) -> None:
    """Refuse a server snapshot the census cannot write: a missing always-written series or a contradiction.

    The census always writes its run time and duration, and per filesystem its flag, the unreadable
    count and every category's flag, ``unclassified`` included; a complete category adds its bytes and
    items. A complete filesystem was measured: its sizes are present, every category is complete and
    the remainder is within the tolerance.
    """
    run = row["run"]
    if set(run) != _DISK_SERVER_METRICS or not row["filesystems"]:
        raise _InvalidSeries("run without its always-written series")
    for fs in row["filesystems"].values():
        values, categories = fs["values"], fs["categories"]
        if {"lu_disk_census_filesystem_complete", "lu_disk_census_filesystem_unreadable_dirs"} - set(values):
            raise _InvalidSeries("filesystem without its always-written series")
        if disk_census.UNCLASSIFIED not in categories:
            raise _InvalidSeries("filesystem without its unclassified category")
        for cat in categories.values():
            flag = cat.get("lu_disk_census_category_complete")
            if flag is None or (flag != 1 and len(cat) != 1):
                raise _InvalidSeries("figures of an incomplete or unflagged category")
            if flag == 1 and {"lu_disk_census_category_bytes", "lu_disk_census_category_items"} - set(cat):
                raise _InvalidSeries("complete category without its figures")
        if values["lu_disk_census_filesystem_complete"] == 1:
            size = values.get("lu_disk_census_filesystem_size_bytes")
            used = values.get("lu_disk_census_filesystem_used_bytes")
            unmeasured = values.get("lu_disk_census_filesystem_unmeasured_bytes")
            if size is None or used is None or unmeasured is None or used > size:
                raise _InvalidSeries("complete filesystem without consistent sizes")
            if abs(unmeasured) > disk_census.TOLERANCE * used:
                raise _InvalidSeries("complete filesystem outside the tolerance")
            if any(cat["lu_disk_census_category_complete"] != 1 for cat in categories.values()):
                raise _InvalidSeries("complete filesystem with an incomplete category")


def _shape_disk_server(server: str, row: dict, previous: dict[tuple[str, str, str], float], *, now: float) -> dict:
    _check_snapshot(row)
    last_run = row["run"]["lu_disk_census_last_run_timestamp_seconds"]
    age = max(0.0, now - last_run)
    filesystems = []
    for fs_name, fs in sorted(row["filesystems"].items()):
        values = fs["values"]
        used = values.get("lu_disk_census_filesystem_used_bytes")
        unmeasured = values.get("lu_disk_census_filesystem_unmeasured_bytes")
        complete = values["lu_disk_census_filesystem_complete"]
        categories = []
        for cat_name, cat in fs["categories"].items():
            size = cat.get("lu_disk_census_category_bytes")
            before = previous.get((server, fs_name, cat_name))
            retention = cat.get("lu_disk_census_category_retention_seconds")
            age_s = cat.get("lu_disk_census_category_oldest_item_age_seconds")
            categories.append({
                "category": cat_name,
                "bytes": _int(size),
                "share": None if size is None or not used else round(size / used, 4),
                "change_7d_bytes": None if size is None or before is None else round(size - before),
                "items": _int(cat.get("lu_disk_census_category_items")),
                "oldest_item_age_s": _int(age_s),
                "retention_days": None if retention is None else round(retention / 86400, 3),
                "over_limit_bytes": _int(cat.get("lu_disk_census_category_over_limit_bytes")),
                "complete": cat.get("lu_disk_census_category_complete") == 1,
            })
        # Largest first; the unclassified remainder last.
        categories.sort(key=lambda c: (c["category"] == disk_census.UNCLASSIFIED, -(c["bytes"] or 0), c["category"]))
        filesystems.append({
            "filesystem": fs_name,
            "size_bytes": _int(values.get("lu_disk_census_filesystem_size_bytes")),
            "used_bytes": _int(used),
            "unmeasured_bytes": _int(unmeasured),
            "unmeasured_share": None if unmeasured is None or not used else round(unmeasured / used, 4),
            "unreadable_dirs": _int(values.get("lu_disk_census_filesystem_unreadable_dirs")),
            "tolerance": disk_census.TOLERANCE,
            "complete": complete == 1,
            "incomplete_reason": None if complete == 1 else fs["reason"],
            "categories": categories,
        })
    if age > DISK_CENSUS_STALE_AFTER_S:
        status, reason = "stale", "census_overdue"
    else:
        status, reason = "ok", None
    return {
        "server": server,
        "status": status,
        "reason_code": reason,
        "census_at": panel_values.isoformat_z(datetime.fromtimestamp(last_run, UTC)),
        "census_age_s": round(age),
        "run_duration_s": row["run"].get("lu_disk_census_run_duration_seconds"),
        "filesystems": filesystems,
    }


def _unknown_disk_server(server: str, reason: str) -> dict:
    return {"server": server, "status": "unknown", "reason_code": reason, "census_at": None, "census_age_s": None,
            "run_duration_s": None, "filesystems": []}


def _disk_reading() -> dict:
    """The disk census of every server, from the census series in the loopback Prometheus.

    Only names validated by the census's own rules and numbers pass; ``instance``, ``job``
    and every other scrape label stay here. A malformed or duplicate series makes the whole
    reading unknown rather than a partial one that reads as complete.
    """
    observed_at = panel_values.isoformat_z(datetime.now(UTC))
    base = {"schema": DISK_SCHEMA, "observed_at": observed_at, "census_stale_after_s": DISK_CENSUS_STALE_AFTER_S}
    # The production server is listed in every reading, unknown whenever its census cannot be read.
    unread = [_unknown_disk_server(PRODUCTION_LINUX_HOST_ID, "no_census_series")]
    try:
        current = _prometheus_vector(_DISK_CURRENT_QUERY)
        week_ago = _prometheus_vector(_DISK_WEEK_AGO_QUERY)
        unreported = _prometheus_vector(_DISK_UNREPORTED_QUERY)
    except Exception as exc:  # whatever stops the loopback read (a refused socket, a harness ban), the reading is unknown
        logger.warning("prometheus disk census read failed: %s", type(exc).__name__)
        return {**base, "status": "unknown", "reason_code": "prometheus_unreachable", "servers": unread,
                "unreported_servers": None}
    try:
        servers = _disk_servers(current, week_ago, now=time.time())
    except _InvalidSeries as exc:
        logger.warning("disk census series refused: %s", exc)
        return {**base, "status": "unknown", "reason_code": "invalid_series", "servers": unread,
                "unreported_servers": None}
    servers.setdefault(PRODUCTION_LINUX_HOST_ID, unread[0])
    count = None
    if not unreported:
        count = 0
    elif len(unreported) == 1 and isinstance(unreported[0], dict):
        value = unreported[0].get("value")
        if isinstance(value, list) and len(value) == 2 and isinstance(value[1], str) and value[1].isdecimal():
            count = int(value[1])
    return {**base, "status": "ok", "reason_code": None, "servers": [servers[key] for key in sorted(servers)],
            "unreported_servers": count}


@router.get("/v1/disk")
async def disk_census_reading(ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Disk use per server, filesystem and category (#2302), from the hourly census series.

    ``status`` is ``unknown`` with a ``reason_code`` when Prometheus cannot be read or a
    series is refused; a server without census series is listed as ``unknown``, and
    ``unreported_servers`` counts node exporters that serve no census. No path is served.
    """
    key = ctx_scoped_ttl_key(ctx, "ops", "disk")
    reading = await cache_get_or_compute_async(key, DISK_TTL_S, _disk_reading)
    payload = {**reading, "stale_after_s": DISK_STALE_AFTER_S}
    return JSONResponse(content=payload, headers=panel_values.snapshot_headers(
        panel_values.observation_age_s(payload.get("observed_at")), DISK_STALE_AFTER_S,
        unavailable=payload.get("status") != "ok",
    ))


# Journal incidents (infra #2275): the host SRE watch writes this snapshot every 12 minutes.
INCIDENTS_SCHEMA = "lu-journal-incidents.v1"
INCIDENTS_READING_SCHEMA = "ops-journal-incidents.v1"
# The writer's own bound: a snapshot older than this no longer describes the journals.
INCIDENTS_STALE_AFTER_S = 30 * 60.0
_INCIDENTS_MAX_BYTES = 2_000_000
_INCIDENT_ID = re.compile(r"^inc-[0-9a-f]{12}$")
# A systemd unit name with no dot in its stem, so a host name is never echoed as one. Mount,
# automount, swap and device units are withheld: their names encode filesystem paths.
_INCIDENT_UNIT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@_-]{0,119}(?:\.(?:service|timer|socket|path|scope|slice|target))?$")
# The writer's public server labels; any other value is withheld.
_INCIDENT_SERVERS = frozenset({"server-1", "server-2"})


def _incidents_path(ctx: MonitorContext) -> Path:
    return ctx.roots.batch_state_dir / "journal-incidents" / "latest.json"


class _InvalidIncident(ValueError):
    """An incident row whose required fields cannot be served as given."""


def _unique_members(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """A JSON object whose every member name is unique: a repeated name would hide its first value."""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate member")
        result[key] = value
    return result


def _non_json_constant(name: str) -> object:
    raise ValueError(f"non-JSON constant {name}")


def _instant(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _incident_row(item: object, *, now: datetime) -> dict:
    """The allow-listed fields of one open incident; any other field (a log sample among them) stays here."""
    if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not _INCIDENT_ID.fullmatch(item["id"]):
        raise _InvalidIncident("id")
    count = item.get("count")
    if type(count) is not int or not 1 <= count <= 10**12:
        raise _InvalidIncident("count")
    first_seen = panel_values.timestamp(item.get("first_seen"))
    last_seen = panel_values.timestamp(item.get("last_seen"))
    if first_seen is None or last_seen is None or len(first_seen) == 10 or len(last_seen) == 10:
        raise _InvalidIncident("time")
    first = _instant(first_seen)
    if _instant(last_seen) < first:
        raise _InvalidIncident("last_seen before first_seen")
    reopened, alerted = item.get("reopened"), item.get("alerted")
    if type(reopened) is not bool or type(alerted) is not bool:
        raise _InvalidIncident("flags")
    unit = item.get("unit")
    return {
        "id": item["id"],
        "server": panel_values.choice(item.get("server"), _INCIDENT_SERVERS),
        "unit": unit if isinstance(unit, str) and _INCIDENT_UNIT.fullmatch(unit) else None,
        "owner": panel_values.task_reference(item.get("owner")),
        "area": panel_values.task_reference(item.get("area")),
        "count": count,
        "first_seen": first_seen,
        "last_seen": last_seen,
        "age_s": round(max(0.0, (now - first).total_seconds())),
        "reopened": reopened,
        "alerted": alerted,
    }


def _incidents_reading(path: Path, *, now: datetime) -> dict:
    """Open journal incidents from the SRE watch's snapshot, oldest first.

    A missing, unreadable, foreign or malformed snapshot is ``unknown`` with no rows, never "no
    incidents". A snapshot whose writer reports an incomplete run is ``unknown`` and a snapshot older
    than the writer's bound is ``stale``; both still list the incidents it holds.
    """
    base: dict[str, object] = {"schema": INCIDENTS_READING_SCHEMA, "requested_at": panel_values.isoformat_z(now),
            "observed_at": None, "read_to": None, "open_count": None, "incidents": []}
    try:
        with path.open("rb") as handle:
            raw = handle.read(_INCIDENTS_MAX_BYTES + 1)
    except FileNotFoundError:
        return {**base, "status": "unknown", "reason_code": "snapshot_missing"}
    except OSError as exc:
        logger.warning("journal incidents snapshot unreadable: %s", type(exc).__name__)
        return {**base, "status": "unknown", "reason_code": "snapshot_unreadable"}
    try:
        if len(raw) > _INCIDENTS_MAX_BYTES:
            raise ValueError("snapshot too large")
        snapshot = json_depth.loads(
            raw, max_depth=16, object_pairs_hook=_unique_members, parse_constant=_non_json_constant
        )
    except (ValueError, RecursionError) as exc:
        logger.warning("journal incidents snapshot refused: %s", type(exc).__name__)
        return {**base, "status": "unknown", "reason_code": "snapshot_invalid"}
    if not isinstance(snapshot, dict) or snapshot.get("schema") != INCIDENTS_SCHEMA:
        return {**base, "status": "unknown", "reason_code": "schema_mismatch"}
    observed_at = panel_values.timestamp(snapshot.get("observed_at"))
    read_to = snapshot.get("read_to")
    if (
        observed_at is None
        or len(observed_at) == 10
        or type(snapshot.get("ok")) is not bool
        or not isinstance(snapshot.get("open"), list)
        or (read_to is not None and panel_values.timestamp(read_to) is None)
    ):
        return {**base, "status": "unknown", "reason_code": "snapshot_invalid"}
    try:
        incidents = [_incident_row(item, now=now) for item in snapshot["open"]]
    except _InvalidIncident as exc:
        # A dropped row would make an incomplete list read as complete.
        logger.warning("journal incident refused: %s", exc)
        return {**base, "status": "unknown", "reason_code": "snapshot_invalid"}
    if len({row["id"] for row in incidents}) != len(incidents):
        return {**base, "status": "unknown", "reason_code": "snapshot_invalid"}
    # By instant: the normalised text drops a whole second's fraction, so ``…:00Z`` sorts after ``…:00.5Z``.
    incidents.sort(key=lambda row: (_instant(row["first_seen"]), row["id"]))
    age = (now - _instant(observed_at)).total_seconds()
    if not snapshot["ok"]:
        status, reason = "unknown", "incomplete_run"
    elif age > INCIDENTS_STALE_AFTER_S:
        status, reason = "stale", "snapshot_stale"
    else:
        status, reason = "ok", None
    return {**base, "status": status, "reason_code": reason, "observed_at": observed_at,
            "read_to": None if read_to is None else panel_values.timestamp(read_to),
            "open_count": len(incidents), "incidents": incidents}


@router.get("/v1/incidents")
def journal_incidents(ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Open journal incidents (infra #2275): id, server, unit, owner, area, count, first and last seen, and age.

    Read per request from the SRE watch's snapshot (one small local file). ``status`` is ``unknown``
    with a ``reason_code`` when the snapshot is missing, foreign, malformed or from an incomplete run,
    and ``stale`` past the writer's 30-minute bound. Only allow-listed fields are served; log text never is.
    """
    payload = {**_incidents_reading(_incidents_path(ctx), now=datetime.now(UTC)),
               "stale_after_s": INCIDENTS_STALE_AFTER_S}
    return JSONResponse(content=payload, headers=panel_values.snapshot_headers(
        panel_values.observation_age_s(payload.get("observed_at")), INCIDENTS_STALE_AFTER_S,
        unavailable=payload.get("status") == "unknown",
    ))


TOOL_READINESS_SCHEMA = "ops-tool-readiness.v1"


def _tool_readiness_reading(batch_state: Path, *, now: datetime) -> dict:
    """Role by server by tool from the newest stored run, with each cell's change since it was last measured.

    No stored run is ``unknown``, never "all tools work". A newest run older than two daily runs is ``stale``.
    """
    base: dict[str, object] = {"schema": TOOL_READINESS_SCHEMA, "observed_at": None, "run_id": None, "counts": None,
                               "cells": [], "open_cases": None, "unreadable_rows": None}
    try:
        runs, unreadable, newest_lost = tool_readiness.read_runs(batch_state)
        cases, _events = tool_readiness.replay(runs)
        rows = tool_readiness.panel_rows(runs, cases)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.warning("tool readiness store refused: %s", type(exc).__name__)
        return {**base, "status": "unknown", "reason_code": "store_unreadable"}
    if newest_lost or not runs:
        reason = "newest_run_unreadable" if newest_lost else "no_run_recorded"
        return {**base, "status": "unknown", "reason_code": reason, "unreadable_rows": unreadable}
    newest = tool_readiness.by_time(runs)[-1]
    finished = _instant(newest["finished_at"])
    stale = now - finished > tool_readiness.STALE_AFTER
    counts = {name: sum(row["status"] == name for row in rows)
              for name in (tool_readiness.PASS, tool_readiness.FAIL, tool_readiness.NOT_RUN)}
    return {**base, "status": "stale" if stale else "ok", "reason_code": "run_overdue" if stale else None,
            "observed_at": panel_values.isoformat_z(finished), "run_id": panel_values.task_reference(newest["run_id"]),
            "counts": counts, "cells": rows, "open_cases": len(cases), "unreadable_rows": unreadable}


@router.get("/v1/tool-readiness")
def tool_readiness_route(ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Whether each agent role has the tools it needs on each server, measured daily by short real tasks (#3073).

    ``status`` is ``unknown`` with a ``reason_code`` when no run is stored, or the store or its
    newest run is unreadable, and ``stale``
    once two daily runs are missing. A cell is ``pass``, ``fail`` or ``not_run``; ``not_run`` measured nothing.
    """
    stale_after_s = tool_readiness.STALE_AFTER.total_seconds()
    payload = {**_tool_readiness_reading(ctx.roots.batch_state_dir, now=datetime.now(UTC)),
               "stale_after_s": stale_after_s}
    return JSONResponse(content=payload, headers=panel_values.snapshot_headers(
        panel_values.observation_age_s(payload.get("observed_at")), stale_after_s,
        unavailable=payload.get("status") == "unknown",
    ))


@router.get("/v1/load-samples")
def load_samples_tail(
    limit: int = Query(50, ge=1, le=load_samples.MAX_SAMPLES), ctx: MonitorContext = Depends(get_ctx)
) -> dict:
    """Read the bounded attribution ring without triggering process collection."""
    return load_samples.tail(ctx.roots.batch_state_dir, limit)
