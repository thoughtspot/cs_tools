from __future__ import annotations

from collections.abc import Coroutine
from typing import Literal
import collections
import datetime as dt
import logging
import pathlib
import zoneinfo

from thoughtspot_tml import Table
from thoughtspot_tml.utils import determine_tml_type
import httpx
import sqlalchemy as sa
import tenacity
import typer

from cs_tools import _types, utils
from cs_tools.api import workflows
from cs_tools.api.client import RESTAPIClient
from cs_tools.cli import (
    _logging,
    custom_types,
    progress as px,
)
from cs_tools.cli.dependencies import ThoughtSpot, depends_on
from cs_tools.cli.ux import AsyncTyper
from cs_tools.sync.base import DatabaseSyncer, Syncer
from cs_tools.sync.sqlite.syncer import SQLite

from . import api_transformer, models

log = logging.getLogger(__name__)
app = AsyncTyper(help="""Explore your ThoughtSpot metadata, in ThoughtSpot!""")


def _warn_incomplete_extract(
    failures: list[workflows.metadata.FetchFailure],
    *,
    load_strategy: str | None,
    load_was_skipped: bool,
    names: dict[str, str] | None = None,
) -> None:
    """
    Report metadata gaps prominently.

    A partial phase still completes, so its progress line shows a checkmark. Without a distinct
    block here, an incomplete extract is indistinguishable from a complete one at a glance.

    The earlier phases already fetched every object's name, so when the caller passes their
    guid -> name lookup, the examples name the affected objects instead of showing bare guids.
    """
    by_kind: dict[tuple[str, str], list[str]] = collections.defaultdict(list)

    for failure in failures:
        by_kind[(failure.fetched, failure.metadata_type)].extend(failure.identifiers)

    def display(identifier: str) -> str:
        return (names or {}).get(identifier, identifier)

    affected = "\n".join(
        f"  [fg-secondary]{f'{fetched} of ' if fetched != 'data' else ''}{metadata_type}[/]: "
        f"{len(identifiers):,} object(s), eg. {', '.join(display(_) for _ in identifiers[:3])}"
        + ("" if len(identifiers) <= 3 else f" (+{len(identifiers) - 3:,} more)")
        for (fetched, metadata_type), identifiers in by_kind.items()
    )

    # "WHERE IS THE LOG FILE?" IS THE FIRST QUESTION ON NEARLY EVERY SUPPORT TICKET --
    # ANSWER IT WITH THIS RUN'S EXACT PATH. OMITTED WHEN NO FILE HANDLER IS CONFIGURED.
    logfile = _logging.active_logfile()
    where_to_look = (
        f"\n\nThe complete list of affected objects and full error details are in this run's logfile:\n{logfile}"
        if logfile
        else ""
    )

    if load_was_skipped:
        outcome = (
            "This run's TRUNCATE load strategy would have replaced your target's existing data with "
            "this incomplete extract, so the load was skipped. Your target was NOT modified. "
            "Re-run to try again."
        )
    elif load_strategy is not None:
        outcome = (
            f"The incomplete data was written with this run's {load_strategy} load strategy, which "
            f"keeps existing data. A later run will fill in the gaps."
        )
    else:
        # FILE SYNCERS (csv, excel, ...) REWRITE THEIR OUTPUT WHOLESALE EVERY RUN -- NOTHING MERGES.
        outcome = "The incomplete data has been written. Re-run to produce a complete extract."

    log.warning(
        f"\n[fg-warn]{'━' * 76}[/]"
        f"\n[fg-error]INCOMPLETE EXTRACT[/] -- some metadata could not be fetched."
        f"\n"
        f"\n{len(failures):,} API request(s) failed after retries, affecting:"
        f"\n{affected}"
        f"\n"
        f"\n{outcome}"
        f"{where_to_look}"
        f"\n[fg-warn]{'━' * 76}[/]"
    )

    # THE CONSOLE BLOCK ABOVE SAMPLES 3 EXAMPLES PER GROUP. SUPPORT WORKS FROM THE LOGFILE,
    # SO WRITE THE COMPLETE LIST THERE -- DEBUG REACHES ONLY THE FILE HANDLER (CONSOLE IS INFO+).
    def labelled(identifier: str) -> str:
        name = (names or {}).get(identifier)
        return f"  {identifier}  {name}" if name else f"  {identifier}"

    manifest = "\n".join(
        f"{f'{fetched} of ' if fetched != 'data' else ''}{metadata_type} ({len(identifiers):,}):\n"
        + "\n".join(labelled(_) for _ in identifiers)
        for (fetched, metadata_type), identifiers in by_kind.items()
    )
    log.debug(f"INCOMPLETE EXTRACT manifest -- every affected object:\n{manifest}")


def _ensure_external_mapping(tml: _types.TML, *, connection_info: dict[str, str]) -> _types.TML:
    """Remap TML object to match the external database."""
    if not isinstance(tml, Table):
        return tml

    identity_translator = str.upper if "SNOWFLAKE" in connection_info["dialect"] else str.casefold

    # DATABASE and SCHEMA are taken as-is.
    tml.table.db = connection_info["database"]
    tml.table.schema = connection_info["schema"]

    # TABLE names are translated to UPPERCASE or lowercase depending on dialect.
    tml.table.db_table = identity_translator(tml.table.db_table)

    # COLUMN names are translated to UPPERCASE or lowercase depending on dialect.
    for column in tml.table.columns:
        column.db_column_name = identity_translator(column.db_column_name)

    # REMOVE THE CONNECTION GUID IF WE ARE USING FALCON
    tml.table.connection.name = None if connection_info["dialect"] == "FALCON" else connection_info["name"]
    tml.table.connection.fqn = None if connection_info["dialect"] == "FALCON" else connection_info["guid"]

    return tml


def _is_in_current_org(metadata_object, *, current_org: int) -> bool:
    """Determine if this object belongs in this org."""
    return current_org in (metadata_object["metadata_header"].get("orgIds", None) or [0])


def _report_tml_import_results(tmls: list[_types.TML], results: list[_types.APIResult]) -> None:
    """
    Log the import status for each submitted TML.

    DEV NOTE: the import response is positionally 1:1 with the TMLs we submitted, in order. Do NOT
    use a result's `request_index` as an index into `tmls` -- it is a server-side ordinal that can
    exceed the number of submitted TMLs, so `tmls[request_index]` raises IndexError.
    """
    for tml, result in zip(tmls, results):
        if result["response"]["status"]["status_code"] == "OK":
            log.info(f"{tml.tml_type_name.upper()} '{tml.name}' successfully imported")


@app.command()
@depends_on(thoughtspot=ThoughtSpot())
def deploy(
    ctx: typer.Context,
    cnxn_guid: _types.GUID = typer.Option(
        ...,
        "--connection-guid",
        help="If deploying to Falcon, use [fg-secondary]falcon[/], otherwise find your GUID in the Connection URL.",
    ),
    database: str = typer.Option(
        ...,
        help=(
            "If deploying to Falcon, use [fg-secondary]cs_tools[/], otherwise use the database name holding Searchable "
            "data."
        ),
    ),
    schema: str = typer.Option(
        ...,
        help=(
            "If deploying to Falcon, use [fg-secondary]falcon_default_schema[/], otherwise use the name of the schema "
            "holding Searchable data."
        ),
    ),
    org_override: str = typer.Option(None, "--org", help="The Org to switch to before performing actions."),
    export: pathlib.Path = typer.Option(
        None,
        click_type=custom_types.Directory(exists=False, make=True),
        help="Download the TML of the SpotApp instead of deploying.",
    ),
) -> _types.ExitCode:
    """Deploy the Searchable SpotApp."""
    ts = ctx.obj.thoughtspot

    if ts.session_context.thoughtspot.is_orgs_enabled and org_override is not None:
        ts.switch_org(org_id=org_override)

    TOOL_TASKS = [
        px.WorkTask(id="CONNECTION", description="Getting details for data source"),
        px.WorkTask(id="CUSTOMIZE", description="Customizing Searchable Model to your cluster"),
        px.WorkTask(id="DEPLOY", description="Deploying TML to ThoughtSpot"),
    ]

    with px.WorkTracker("Deploying Searchable", tasks=TOOL_TASKS) as tracker:
        with tracker["CONNECTION"]:
            connection = ""
            db_dialect = ""

            if cnxn_guid.lower() == "falcon":
                db_dialect = "FALCON"

            else:
                c = ts.api.metadata_search(guid=cnxn_guid)
                r = utils.run_sync(c)
                _ = r.json()

                try:
                    d = next(iter(_))
                except StopIteration:
                    log.error(f"Could not find a connection with guid {cnxn_guid}")
                    return 1
                else:
                    connection = d["metadata_name"]
                    db_dialect = d["metadata_header"]["type"]

        with tracker["CUSTOMIZE"]:
            HERE = pathlib.Path(__file__).parent
            tmls: list[_types.TML] = []

            connection_info = {
                "dialect": db_dialect,
                "name": connection,
                "guid": cnxn_guid,
                "database": database,
                "schema": schema,
            }

            # LOAD THE BUNDLED TML AND CUSTOMIZE IT TO THE EXTERNAL DATABASE
            for path in HERE.glob("**/*.tml"):
                tml = determine_tml_type(path=path).load(path=path)
                tml = _ensure_external_mapping(tml, connection_info=connection_info)

                # ENFORCE THOUGHTSPOT METADATA TO BE IN UPPERCASE (in case the admin imported the tables already)
                if isinstance(tml, Table):
                    tml.table.name = tml.table.name.upper()

                # fmt: off
                falcon_and_tsbi_table = "FALCON"     in db_dialect and "TS_BI_SERVER.table.tml" in path.name
                embrace_and_tsbi_view = "FALCON" not in db_dialect and "TS_BI_SERVER.view.tml"  in path.name
                # fmt: on

                # NO NEED TO REPLICATE TS_BI_SERVER IN FALCON, WE'LL USE A SAGE VIEW INSTEAD.
                if falcon_and_tsbi_table or embrace_and_tsbi_view:
                    continue

                # ENFORCE FALCON CLUSTER GUID
                if "FALCON" in db_dialect and "TS_BI_SERVER.view.tml" in path.name:
                    tml.view.formulas[-1].expr = f"'{ts.session_context.thoughtspot.cluster_id}'"

                tmls.append(tml)

                if export is not None:
                    tml.dump(path=export.joinpath(path.name))  # type: ignore[attr-defined]

        with tracker["DEPLOY"]:
            if export is not None:
                return 0

            try:
                c = workflows.metadata.tml_import(tmls=tmls, policy="ALL_OR_NONE", timeout=60 * 15, http=ts.api)
                d = utils.run_sync(c)
            except httpx.HTTPError as e:
                log.error(f"Failed to call metadata/tml/import.. {e}")
                return 1

            _report_tml_import_results(tmls, d)

    return 0


@app.command()
@depends_on(thoughtspot=ThoughtSpot())
def audit_logs(
    ctx: typer.Context,
    syncer: Syncer = typer.Option(
        ...,
        click_type=custom_types.Syncer(models=[models.AuditLogs]),
        help="protocol and path for options to pass to the syncer",
        rich_help_panel="Syncer Options",
    ),
    last_k_days: int = typer.Option(1, help="how many days of audit logs to fetch", min=1, max=30),
    window_end: Literal["NOW", "TODAY_START_UTC", "TODAY_START_LOCAL"] = typer.Option(
        "NOW", help="how to track events through time"
    ),
) -> _types.ExitCode:
    """
    Extract audit logs from your ThoughtSpot platform.

    ThoughtSpot's retention policy for audit logs is 30 days.
    """
    ts = ctx.obj.thoughtspot

    if window_end == "NOW":
        utc_terminal_end = dt.datetime.now(tz=dt.timezone.utc)

    if window_end == "TODAY_START_UTC":
        utc_terminal_end = dt.datetime.now(tz=dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)

    if window_end == "TODAY_START_LOCAL":
        utc_terminal_end = (
            dt.datetime.now(tz=dt.timezone.utc)
            .astimezone(tz=ts.session_context.thoughtspot.tz)
            .replace(hour=0, minute=0, second=0, microsecond=0)
        )

    TOOL_TASKS = [
        px.WorkTask(id="COLLECT", description="Fetching data from ThoughtSpot"),
        px.WorkTask(id="CLEAN", description="Transforming API results"),
        px.WorkTask(id="DUMP_DATA", description=f"Sending data to {syncer.name}"),
    ]

    with px.WorkTracker("Fetching Audit Logs Data", tasks=TOOL_TASKS) as tracker:
        with tracker["COLLECT"]:
            _: list[_types.APIResult] = []

            for days in range(last_k_days):
                beg = utc_terminal_end - dt.timedelta(days=days + 1)
                end = utc_terminal_end - dt.timedelta(days=days)
                c = ts.api.logs_fetch(utc_start=beg, utc_end=end)
                r = utils.run_sync(c)

                if r.is_error:
                    log.error("Failed to call the Audit Logs API, see logs for details..")
                    log.debug(f"API Response:\n{r.text}")
                    return 1

                _.append(r.json())

        with tracker["CLEAN"]:
            d = api_transformer.ts_audit_logs(data=_, cluster=ts.session_context.thoughtspot.cluster_id)

        with tracker["DUMP_DATA"]:
            syncer.dump("ts_audit_logs", data=d)

    return 0


@app.command()
@depends_on(thoughtspot=ThoughtSpot())
def bi_server(
    ctx: typer.Context,
    syncer: Syncer = typer.Option(
        ...,
        click_type=custom_types.Syncer(models=[models.BIServer]),
        help="protocol and path for options to pass to the syncer",
        rich_help_panel="Syncer Options",
    ),
    from_date: custom_types.Date = typer.Option(..., help="inclusive lower bound of rows to select from TS: BI Server"),
    to_date: custom_types.Date = typer.Option(..., help="inclusive upper bound of rows to select from TS: BI Server"),
    org_override: str = typer.Option(None, "--org", help="The Org to switch to before performing actions."),
    compact: bool = typer.Option(True, "--compact / --full", help="If compact, add  [User Action] != {null} 'invalid'"),
) -> _types.ExitCode:
    """
    Extract usage statistics from your ThoughtSpot platform.

    To extract one day of data, set [b cyan]--from-date[/] and [b cyan]--to-date[/] to the same value.
    \b
    Fields extracted from TS: BI Server
        - incident id           - timestamp detailed    - url
        - http response code    - browser type          - client type
        - client id             - answer book guid      - viz id
        - user id               - user action           - query text
        - response size         - latency (us)          - database latency (us)
        - impressions
    """
    assert isinstance(from_date, dt.date), f"Could not coerce from_date '{from_date}' to a date."
    assert isinstance(to_date, dt.date), f"Could not coerce to_date '{to_date}' to a date."
    ts = ctx.obj.thoughtspot

    CLUSTER_UUID = ts.session_context.thoughtspot.cluster_id

    # DEV NOTE: @boonhapus, 2025/02/18
    #   BI Server on SaaS is held in ThoughtSpot's multi-tenant Snowflake database,
    #   which is set to UTC, whereas BI Server on Software is held in Falcon and set to
    #   whatever timezone the cluster is.
    TZ_UTC = zoneinfo.ZoneInfo("UTC")
    TS_BI_TIMEZONE = TZ_UTC if ts.session_context.thoughtspot.is_cloud else ts.session_context.thoughtspot.timezone

    if syncer.protocol == "falcon":
        log.error("Falcon Syncer is not supported for TS: BI Server reflection.")
        models.BIServer.__table__.drop(syncer.engine)
        return 1

    if (to_date - from_date) > dt.timedelta(days=31):  # type: ignore[operator]
        log.warning("Due to how the Search API functions, it's recommended to request no more than 1 month at a time.")

    # DEV NOTE: @boonhapus
    # As of 9.10.0.cl , TS: BI Server only resides in the Primary Org(0), so switch to it
    if ts.session_context.thoughtspot.is_orgs_enabled:
        ts.switch_org(org_id=0)

    if org_override is not None:
        c = workflows.metadata.fetch_one(identifier=org_override, metadata_type="ORG", attr_path="id", http=ts.api)
        _ = utils.run_sync(c)
        org_override = _

    SEARCH_DATA_DATE_FMT = "%m/%d/%Y"
    SEARCH_TOKENS = (
        "[incident id] [timestamp].'detailed' [url] [http response code] "
        "[browser type] [browser version] [client type] [client id] [answer book guid] "
        "[viz id] [user id] [user action] [query text] [response size] [latency (us)] "
        "[database latency (us)] [impressions] [timestamp] != 'today'"
        # FOR DATA QUALITY PURPOSES
        + " [incident id] != [incident id].{null}"
        # CONDITIONALS BASED ON CLI OPTIONS OR ENVIRONMENT
        + ("" if not compact else " [user action] != [user action].invalid [user action].{null}")
        + ("" if from_date is None else f" [timestamp] >= '{from_date.strftime(SEARCH_DATA_DATE_FMT)}'")
        + ("" if to_date is None else f" [timestamp] <= '{to_date.strftime(SEARCH_DATA_DATE_FMT)}'")
        + ("" if not ts.session_context.thoughtspot.is_orgs_enabled else " [org id]")
        + ("" if org_override is None else f" [org id] = {org_override}")
        # PAGES ONLY LINE UP WHEN THE ROWS ARE IN A STABLE ORDER, SEE workflows.search
        + " sort by [incident id]"
    )

    TOOL_TASKS = [
        px.WorkTask(id="SEARCH", description="Fetching data from ThoughtSpot"),
        px.WorkTask(id="CLEAN", description="Transforming API results"),
        px.WorkTask(id="DUMP_DATA", description=f"Sending data to {syncer.name}"),
    ]

    with px.WorkTracker("Fetching TS: BI Server Data", tasks=TOOL_TASKS) as tracker:
        with tracker["SEARCH"]:
            c = workflows.search(worksheet="TS: BI Server", query=SEARCH_TOKENS, timezone=TS_BI_TIMEZONE, http=ts.api)
            _ = utils.run_sync(c)

        with tracker["CLEAN"]:
            d = api_transformer.ts_bi_server(data=_, cluster=CLUSTER_UUID)

        with tracker["DUMP_DATA"]:
            syncer.dump("ts_bi_server", data=d)

    return 0


# A SCHEDULE WITH ITS FULL RUN HISTORY IS ~3KB ON THE WIRE. ONE UNBOUNDED REQUEST ON A CLUSTER WITH
# THOUSANDS OF SCHEDULES WOULD BE A SINGLE MULTI-MB RESPONSE AGAINST A FLAT TIMEOUT -- THE SAME SHAPE
# THAT MAKES THE DEPENDENTS FETCH TIME OUT ON LARGE CLUSTERS. 500 KEEPS EACH PAGE AROUND 1.5MB.
SCHEDULE_PAGE_SIZE = 500


def _fetch_schedules(http: RESTAPIClient, *, org_id: int) -> list[_types.APIResult]:
    """
    Every schedule visible in the session's current org, with its full run history.

    Pages through schedules/search. A page the cluster cannot answer (endpoint missing on older
    releases, a timeout, a server under pressure) is a warning, not a failed extract: the pages
    already fetched are kept and the gap is logged.
    """
    schedules: list[_types.APIResult] = []

    while True:
        c = http.schedules_search(
            record_size=SCHEDULE_PAGE_SIZE,
            record_offset=len(schedules),
            history_runs_options={"include_history_runs": True, "record_size": -1},
        )

        try:
            try:
                r = utils.run_sync(c)
            except tenacity.RetryError as e:
                # RESULT-BASED EXHAUSTION (429/502/503/504) WRAPS THE LAST RESPONSE; EXCEPTION-BASED
                # EXHAUSTION RE-RAISES THE TRANSPORT ERROR AND IS CAUGHT BELOW.
                if e.last_attempt.failed:
                    raise
                r = e.last_attempt.result()
        except httpx.HTTPError as e:
            log.warning(
                f"Could not fetch schedules in org {org_id} at record_offset {len(schedules)} "
                f"({type(e).__name__}: {e}), keeping the {len(schedules):,} fetched so far.."
            )
            break

        if not r.is_success:
            log.warning(
                f"Could not fetch schedules in org {org_id} at record_offset {len(schedules)} "
                f"(HTTP {r.status_code}), keeping the {len(schedules):,} fetched so far.."
            )
            break

        page = r.json()
        schedules.extend(page)

        if len(page) < SCHEDULE_PAGE_SIZE:
            break

    return schedules


@app.command()
@depends_on(thoughtspot=ThoughtSpot())
def metadata(
    ctx: typer.Context,
    # tables: List[str] = typer.Option(None, help="table names to collect data on, can be specified multiple times"),
    include_column_access: bool = typer.Option(
        False,
        "--include-column-access",
        help="if specified, include security controls for Column Level Security as well",
    ),
    include_schedules: bool = typer.Option(
        False,
        "--include-schedules",
        help="if specified, also extract Liveboard schedules and their recent run history",
    ),
    org_override: str = typer.Option(None, "--org", help="The Org to switch to before performing actions."),
    syncer: Syncer = typer.Option(
        ...,
        click_type=custom_types.Syncer(models=models.METADATA_MODELS),
        help="protocol and path for options to pass to the syncer",
        rich_help_panel="Syncer Options",
    ),
) -> _types.ExitCode:
    """
    Extract metadata from your ThoughtSpot platform.

    \b
    See the full data model extract at the link below:
      [url]https://thoughtspot.github.io/cs_tools/cs-tools/searchable[/]
    """
    ts = ctx.obj.thoughtspot

    if not ts.session_context.user.is_admin:
        log.warning("Searchable is meant to be run from an Admin-level context, your results may vary..")

    # OPT-IN TABLES ARE REGISTERED HERE, NOT IN METADATA_MODELS, SO A DEFAULT RUN NEVER CREATES THEM.
    extract_models = [*models.METADATA_MODELS, *(models.SCHEDULE_MODELS if include_schedules else [])]

    if include_schedules and isinstance(syncer, DatabaseSyncer):
        syncer.ensure_tables(models.SCHEDULE_MODELS)

    temp = SQLite(
        database_path=ts.config.temp_dir / "temp.db",
        pragma_speedy_inserts=True,
        models=extract_models,
        load_strategy="UPSERT",
    )

    # Silence the intermediate logger.
    logging.getLogger("cs_tools.sync.sqlite.syncer").setLevel(logging.CRITICAL)

    TOOL_TASKS = [
        px.WorkTask(id="PREPARING", description="Preparing for data collection"),
        px.WorkTask(id="ORGS_COUNT", description="Collecting data from ThoughtSpot"),
        px.WorkTask(id="TS_ORG", description="  Fetching [fg-secondary]ORG[/] data"),
        px.WorkTask(id="TS_GROUP", description="  Fetching [fg-secondary]GROUP[/] data"),
        px.WorkTask(id="TS_PRIVILEGE", description="  Fetching [fg-secondary]PRIVILEGE[/] data"),
        px.WorkTask(id="TS_USER", description="  Fetching [fg-secondary]USER[/] data"),
        px.WorkTask(id="TS_TAG", description="  Fetching [fg-secondary]TAG[/] data"),
        px.WorkTask(id="TS_METADATA", description="  Fetching [fg-secondary]METADATA[/] data"),
        px.WorkTask(id="TS_COLUMN", description="  Fetching [fg-secondary]COLUMN[/] data"),
        px.WorkTask(id="TS_DEPENDENT", description="  Fetching [fg-secondary]DEPENDENT[/] data"),
        px.WorkTask(id="TS_ACCESS", description="  Fetching [fg-secondary]ACCESS[/] data"),
        *(
            [px.WorkTask(id="TS_SCHEDULE", description="  Fetching [fg-secondary]SCHEDULE[/] data")]
            if include_schedules
            else []
        ),
        px.WorkTask(id="DUMP_DATA", description=f"Sending data to {syncer.name}"),
    ]

    with px.WorkTracker("", tasks=TOOL_TASKS) as tracker:
        with tracker["PREPARING"]:
            CLUSTER_UUID = ts.session_context.thoughtspot.cluster_id

            # FETCH ALL ORG IDs WE'LL NEED TO COLLECT FROM
            if ts.session_context.thoughtspot.is_orgs_enabled:
                c = ts.api.orgs_search()
                r = utils.run_sync(c)
                orgs = [_ for _ in r.json() if org_override is None or _["name"].casefold() == org_override.casefold()]
            else:
                orgs = [{"id": 0, "name": "ThoughtSpot"}]

            if not orgs:
                log.error(f"Could not find any orgs with name '{org_override}' to collect data from.")
                return 1

            tracker["ORGS_COUNT"].total = len(orgs)

            # DUMP CLUSTER DATA
            d = api_transformer.ts_cluster(data=ts.session_context)
            temp.dump(models.Cluster.__tablename__, data=d)

        tracker["ORGS_COUNT"].start()

        # LOOP THROUGH EACH ORG COLLECTING DATA
        if org_override is not None:
            collect_info = True
        else:
            collect_info = False

        # ANY FETCH CAN FAIL AFTER RETRIES (DEPENDENT LISTS IN PARTICULAR ARE UNBOUNDED AND
        # CANNOT BE PAGINATED, SO THOSE REQUESTS CAN ALWAYS TIME OUT; PERMISSIONS ARE THE MOST
        # SERVER-EXPENSIVE DATA WE ASK FOR). COLLECT THE GAPS ACROSS EVERY PHASE AND ORG, AND
        # REPORT THEM ONCE, AT THE END.
        fetch_failures: list[workflows.metadata.FetchFailure] = []

        # NAMES FOR THE END-OF-RUN GAP REPORT -- THE INVENTORY AND COLUMN PHASES SEE EVERY
        # OBJECT'S NAME BEFORE THE FAILURE-PRONE PHASES RUN, SO GAPS CAN BE NAMED, NOT JUST
        # COUNTED AS GUIDS.
        guid_names: dict[str, str] = {}

        for org in orgs:
            tracker.title = f"Fetching Data in [fg-secondary]{org['name']}[/] (Org {org['id']})"
            seen_guids: dict[_types.APIObjectType, set[_types.GUID]] = collections.defaultdict(set)
            seen_columns: list[list[_types.GUID]] = []
            # TODO: REMOVE AFTER 10.3.0.SW is n-1 (see COMPAT_GUIDS ref below.)
            seen_group_guids: set[_types.GUID] = set()

            with tracker["TS_ORG"]:
                if not ts.session_context.thoughtspot.is_orgs_enabled:
                    _ = [{"id": 0, "name": "ThoughtSpot", "description": "Your cluster is not orgs enabled."}]
                else:
                    ts.switch_org(org_id=org["id"])
                    c = ts.api.orgs_search()
                    r = utils.run_sync(c)
                    _ = r.json()

                # DUMP ORG DATA
                d = api_transformer.ts_org(data=_, cluster=CLUSTER_UUID)
                temp.dump(models.Org.__tablename__, data=d)

            with tracker["TS_GROUP"]:
                c = ts.api.groups_search_v1()
                r = utils.run_sync(c)
                _ = r.json()

                # commenting out calling of v2 api for CWT customer
                # c = workflows.paginator(ts.api.groups_search, record_size=5_000, timeout=60 * 15)
                # _ = utils.run_sync(c)

                # DUMP GROUP DATA
                d = api_transformer.to_group_v1(data=_, cluster=CLUSTER_UUID)
                temp.dump(models.Group.__tablename__, data=d)

                # TODO: REMOVE AFTER 10.3.0.SW is n-1 (see COMPAT_GUIDS ref below.)
                seen_group_guids.update([group["group_guid"] for group in d])

                # DUMP GROUP->GROUP_MEMBERSHIP DATA
                d = api_transformer.to_group_membership(data=_, cluster=CLUSTER_UUID)
                temp.dump(models.GroupMembership.__tablename__, data=d)

            with tracker["TS_PRIVILEGE"]:
                # TODO: ROLE->PRIVILEGE DATA.
                # TODO: GROUP->ROLE DATA.

                # DUMP GROUP->PRIVILEGE DATA
                d = api_transformer.to_group_privilege(data=_, cluster=CLUSTER_UUID)
                temp.dump(models.GroupPrivilege.__tablename__, data=d)

            if org["id"] == 0 or collect_info:
                with tracker["TS_USER"]:
                    c = workflows.paginator(ts.api.users_search, record_size=5_000, timeout=60 * 15)
                    _ = utils.run_sync(c)

                    # DUMP USER DATA
                    d = api_transformer.ts_user(data=_, cluster=CLUSTER_UUID)
                    temp.dump(models.User.__tablename__, data=d)

                    # DUMP USER->ORG_MEMBERSHIP DATA
                    d = api_transformer.ts_org_membership(data=_, cluster=CLUSTER_UUID)
                    temp.dump(models.OrgMembership.__tablename__, data=d)

                    # DUMP USER->GROUP_MEMBERSHIP DATA
                    d = api_transformer.ts_group_membership(data=_, cluster=CLUSTER_UUID)
                    temp.dump(models.GroupMembership.__tablename__, data=d)
                collect_info = False
            elif org["id"] != 0:
                log.info(f"Skipping USER data fetch for non-primary org (ID: {org['id']}) as it was already fetched.")

            with tracker["TS_TAG"]:
                c = ts.api.tags_search()
                r = utils.run_sync(c)
                _ = r.json()

                # DUMP TAG DATA
                d = api_transformer.ts_tag(data=_, cluster=CLUSTER_UUID, current_org=org["id"])
                temp.dump(models.Tag.__tablename__, data=d)

            with tracker["TS_METADATA"]:
                c = workflows.metadata.fetch_all(
                    metadata_types=["CONNECTION", "LOGICAL_TABLE", "LIVEBOARD", "ANSWER"], http=ts.api
                )
                _ = utils.run_sync(c)

                # COLLECT GUIDS FOR LATER ON.. THIS WILL BE MORE EFFICIENT THAN metadata.fetch_all MULTIPLE TIMES.
                for metadata in _:
                    if _is_in_current_org(metadata, current_org=org["id"]):
                        seen_guids[metadata["metadata_type"]].add(metadata["metadata_id"])
                        guid_names[metadata["metadata_id"]] = f"'{metadata['metadata_name']}'"

                # DUMP DATA_SOURCE DATA
                d = api_transformer.ts_data_source(data=_, cluster=CLUSTER_UUID)
                temp.dump(models.DataSource.__tablename__, data=d)

                # DUMP METDATA_OBJECT DATA
                d = api_transformer.ts_metadata_object(data=_, cluster=CLUSTER_UUID)
                temp.dump(models.MetadataObject.__tablename__, data=d)

                # DUMP TAGGED_OBJECT DATA
                d = api_transformer.ts_tagged_object(data=_, cluster=CLUSTER_UUID)
                temp.dump(models.TaggedObject.__tablename__, data=d)

            with tracker["TS_COLUMN"]:
                # USE include_hidden_objects=True BECAUSE HIDDEN COLUMNS ON A LOGICAL_TABLE AREN'T RETURNED WITHOUT IT.
                g = {"LOGICAL_TABLE": seen_guids["LOGICAL_TABLE"]}
                c = workflows.metadata.fetch(
                    typed_guids=g,
                    include_details=True,
                    include_hidden_objects=True,
                    failures=fetch_failures,
                    http=ts.api,
                )
                _ = utils.run_sync(c)

                # COLLECT GUIDS FOR LATER ON.. THIS WILL BE MORE EFFICIENT THAN metadata.fetch_all MULTIPLE TIMES.
                for metadata in _:
                    if _is_in_current_org(metadata, current_org=org["id"]):
                        seen_guids["CONNECTION"].add(metadata["metadata_detail"]["dataSourceId"])

                        if not metadata["metadata_detail"]["columns"]:
                            log.warning(
                                f"LOGICAL_TABLE '{metadata['metadata_header']['name']}' ({metadata['metadata_id']}) "
                                f"somehow has no columns, skipping.."
                            )
                            continue

                        table_name = metadata["metadata_header"]["name"]
                        for column in metadata["metadata_detail"]["columns"]:
                            guid_names[column["header"]["id"]] = f"'{column['header']['name']}' ({table_name})"

                        seen_columns.append([_["header"]["id"] for _ in metadata["metadata_detail"]["columns"]])

                # DUMP METDATA_OBJECT DATA (UPSERT LOGICAL_TABLE with .data_source_guid)
                d = api_transformer.ts_metadata_object(data=_, cluster=CLUSTER_UUID)
                temp.dump(models.MetadataObject.__tablename__, data=d)

                # DUMP METADATA_COLUMN DATA
                d = api_transformer.ts_metadata_column(data=_, cluster=CLUSTER_UUID)
                temp.dump(models.MetadataColumn.__tablename__, data=d)

                # DUMP COLUMN_SYNONYM DATA
                d = api_transformer.ts_column_synonym(data=_, cluster=CLUSTER_UUID)
                temp.dump(models.ColumnSynonym.__tablename__, data=d)

            with tracker["TS_DEPENDENT"]:
                c = workflows.metadata.fetch(
                    typed_guids={"LOGICAL_COLUMN": seen_columns},
                    include_dependent_objects=True,
                    dependent_objects_record_size=-1,
                    failures=fetch_failures,
                    http=ts.api,
                )
                _ = utils.run_sync(c)

                # DUMP DEPENDENT_OBJECT DATA
                d = api_transformer.ts_metadata_dependent(data=_, cluster=CLUSTER_UUID)
                temp.dump(models.DependentObject.__tablename__, data=d)

            with tracker["TS_ACCESS"]:
                # TODO: REMOVE AFTER 10.3.0.SW is n-1
                COMPAT_TS_VERSION = ts.session_context.thoughtspot.version
                COMPAT_GUIDS = seen_group_guids

                if include_column_access:
                    seen_guids["LOGICAL_COLUMN"] = seen_columns

                c = workflows.metadata.permissions(
                    typed_guids=seen_guids,
                    compat_ts_version=COMPAT_TS_VERSION,
                    failures=fetch_failures,
                    http=ts.api,
                )
                _ = utils.run_sync(c)

                # DUMP COLUMN_SYNONYM DATA
                d = api_transformer.ts_metadata_permissions(
                    data=_,
                    compat_ts_version=COMPAT_TS_VERSION,
                    compat_all_group_guids=COMPAT_GUIDS,
                    cluster=CLUSTER_UUID,
                )
                temp.dump(models.SharingAccess.__tablename__, data=d)

            if include_schedules:
                with tracker["TS_SCHEDULE"]:
                    # ONE PAGED CALL PER ORG: schedules/search IS SCOPED TO THE SESSION'S CURRENT ORG. HISTORY
                    # IS A ROLLING ~30 DAY WINDOW ON THE SERVER, SO WE ASK FOR ALL OF IT EVERY TIME AND LET
                    # UPSERT ACCUMULATE.
                    _ = _fetch_schedules(ts.api, org_id=org["id"])

                    # DUMP SCHEDULE DATA
                    d = api_transformer.ts_schedule(data=_, cluster=CLUSTER_UUID, org_id=org["id"])
                    temp.dump(models.Schedule.__tablename__, data=d)

                    # DUMP SCHEDULE_RUN DATA
                    d = api_transformer.ts_schedule_run(data=_, cluster=CLUSTER_UUID, org_id=org["id"])
                    temp.dump(models.ScheduleRun.__tablename__, data=d)

            # INCREASE THE PROGRESS BAR SINCE WE'RE DONE WITH THIS ORG
            tracker["ORGS_COUNT"].advance(step=1)

        tracker["ORGS_COUNT"].stop()

        is_truncate_load_strategy = isinstance(syncer, DatabaseSyncer) and syncer.load_strategy == "TRUNCATE"

        # A TRUNCATE LOAD REPLACES THE TARGET WHOLESALE. REFUSE TO SWAP COMPLETE DATA FOR AN
        # INCOMPLETE EXTRACT -- LEAVE WHAT THE CUSTOMER ALREADY HAS AND LET THEM RE-RUN. APPEND
        # AND UPSERT ARE ADDITIVE, SO THEY PROCEED AND A LATER RUN FILLS IN THE GAPS.
        if fetch_failures and is_truncate_load_strategy:
            tracker["DUMP_DATA"].skip(reason="incomplete extract")
            _warn_incomplete_extract(fetch_failures, load_strategy="TRUNCATE", load_was_skipped=True, names=guid_names)
            return 1

        with tracker["DUMP_DATA"]:
            # WRITE ALL THE COMBINED DATA TO THE TARGET SYNCER
            for model in extract_models:
                streamer = temp.read_stream(tablename=model.__tablename__, batch=1_000_000)

                for idx, rows in enumerate(streamer, start=1):
                    if is_truncate_load_strategy:
                        syncer.load_strategy = "TRUNCATE" if idx == 1 else "APPEND"

                    syncer.dump(model.__tablename__, data=rows)

    if fetch_failures:
        strategy = syncer.load_strategy if isinstance(syncer, DatabaseSyncer) else None
        _warn_incomplete_extract(fetch_failures, load_strategy=strategy, load_was_skipped=False, names=guid_names)
        return 1

    return 0


@app.command()
@depends_on(thoughtspot=ThoughtSpot())
def tml(
    ctx: typer.Context,
    org_override: str = typer.Option(None, "--org", help="The Org to switch to before performing actions."),
    input_types: custom_types.MultipleInput = typer.Option(
        ...,
        "--metadata-type",
        help="The type of TML to export.",
        click_type=custom_types.MultipleInput(
            choices=["MODEL", "LIVEBOARD", "__CONNECTION__", "__TABLE__", "__VIEW__", "__SQL_VIEW__", "__ANSWER__"]
        ),
    ),
    strategy: Literal["DELTA", "SNAPSHOT"] = typer.Option(
        "DELTA",
        help=(
            "SNAPSHOT fetches all objects, DELTA only fetches modified object since the last snapshot (this option "
            "only works with Database Syncers)"
        ),
    ),
    tml_format: Literal["JSON", "YAML"] = typer.Option("YAML", help="The data format to save the TML data in."),
    directory: pathlib.Path = typer.Option(
        None,
        help="The directory to additionally save TMLs to.",
        click_type=custom_types.Directory(exists=False, make=True),
    ),
    syncer: Syncer = typer.Option(
        ...,
        click_type=custom_types.Syncer(models=[models.MetadataTML]),
        help="protocol and path for options to pass to the syncer",
        rich_help_panel="Syncer Options",
    ),
) -> _types.ExitCode:
    """Snapshot your TML to a Syncer."""
    ts = ctx.obj.thoughtspot

    filter_types = set(input_types)

    # ADD SUBTYPES OF COMMON FRIENDLY INPUT TYPES.
    if "TABLE" in input_types:
        filter_types.update(["ONE_TO_ONE_LOGICAL", "USER_DEFINED"])

    if "VIEW" in input_types:
        filter_types.update(["AGGR_WORKSHEET"])

    if "MODEL" in input_types:
        filter_types.update(["WORKSHEET"])

    temp = SQLite(
        database_path=ts.config.temp_dir / "temp.db",
        pragma_speedy_inserts=True,
        models=[models.MetadataTML],
        load_strategy="UPSERT",
    )

    # Silence the intermediate logger.
    logging.getLogger("cs_tools.sync.sqlite.syncer").setLevel(logging.CRITICAL)

    TOOL_TASKS = [
        px.WorkTask(id="PREPARING", description="Preparing for data collection"),
        px.WorkTask(id="ORGS_COUNT", description="Collecting data from ThoughtSpot"),
        px.WorkTask(id="TS_METADATA", description="  Fetching metadata"),
        px.WorkTask(id="EXPORT", description="  Exporting TML data"),
        px.WorkTask(id="DUMP_DATA", description=f"Sending data to {syncer.name}"),
    ]

    with px.WorkTracker("", tasks=TOOL_TASKS) as tracker:
        with tracker["PREPARING"]:
            CLUSTER_UUID = ts.session_context.thoughtspot.cluster_id

            # FETCH ALL ORG IDs WE'LL NEED TO COLLECT FROM
            if ts.session_context.thoughtspot.is_orgs_enabled:
                c = ts.api.orgs_search()
                r = utils.run_sync(c)
                orgs = [_ for _ in r.json() if org_override is None or _["name"].casefold() == org_override.casefold()]
            else:
                orgs = [{"id": 0, "name": "ThoughtSpot"}]

            if not orgs:
                log.error(f"Could not find any orgs with name '{org_override}' to collect data from.")
                return 1

            tracker["ORGS_COUNT"].total = len(orgs)

        tracker["ORGS_COUNT"].start()

        # LOOP THROUGH EACH ORG COLLECTING DATA
        for org in orgs:
            tracker.title = f"Fetching Data in [fg-secondary]{org['name']}[/] (Org {org['id']})"

            if ts.session_context.thoughtspot.is_orgs_enabled:
                ts.switch_org(org_id=org["id"])

            with tracker["TS_METADATA"]:
                metadata_types = {_types.lookup_metadata_type(_, mode="FRIENDLY_TO_API") for _ in input_types}
                c = workflows.metadata.fetch_all(metadata_types=metadata_types, http=ts.api)
                _ = utils.run_sync(c)

                # DISCARD OBJECTS WHICH ARE NOT ALLOWED BASED ON THE INPUT TYPES.
                d = [
                    metadata_object
                    for metadata_object in api_transformer.ts_metadata_object(data=_, cluster=CLUSTER_UUID)
                    if {metadata_object["object_type"], metadata_object["object_subtype"]}.intersection(filter_types)
                ]

                if strategy == "DELTA" and isinstance(syncer, DatabaseSyncer):
                    q = sa.text(f"""SELECT MAX(modified) AS latest_dt FROM {models.MetadataTML.__tablename__}""")

                    if r := syncer.session.execute(q).scalar():
                        latest_dt_naive = r if isinstance(r, dt.datetime) else dt.datetime.fromisoformat(r)
                        latest_dt = latest_dt_naive.astimezone(tz=dt.timezone.utc)
                        d = [_ for _ in d if _["modified"] >= latest_dt or _["created"] >= latest_dt]

            with tracker["EXPORT"]:
                coros: list[Coroutine] = []

                for metadata_object in d:
                    opts = {
                        "directory": directory,
                        "export_schema_version": "V2" if metadata_object["object_subtype"] == "MODEL" else "V1",
                        "edoc_format": tml_format,
                    }
                    c = workflows.metadata.tml_export(guid=metadata_object["object_guid"], **opts, http=ts.api)
                    coros.append(c)

                c = utils.bounded_gather(*coros, max_concurrent=4)
                _ = utils.run_sync(c)

                d = api_transformer.ts_metadata_tml(
                    metadata_info=d, tml_info=_, edoc_format=tml_format, cluster=CLUSTER_UUID, org_id=org["id"]
                )
                temp.dump(models.MetadataTML.__tablename__, data=d)

            # INCREASE THE PROGRESS BAR SINCE WE'RE DONE WITH THIS ORG
            tracker["ORGS_COUNT"].advance(step=1)

        tracker["ORGS_COUNT"].stop()

        with tracker["DUMP_DATA"]:
            # WRITE ALL THE COMBINED DATA TO THE TARGET SYNCER
            is_truncate_load_strategy = isinstance(syncer, DatabaseSyncer) and syncer.load_strategy == "TRUNCATE"
            streamer = temp.read_stream(tablename=models.MetadataTML.__tablename__, batch=1_000_000)

            for idx, rows in enumerate(streamer, start=1):
                if is_truncate_load_strategy:
                    syncer.load_strategy = "TRUNCATE" if idx == 1 else "APPEND"

                syncer.dump(models.MetadataTML.__tablename__, data=rows)

    return 0


@app.command()
@depends_on(thoughtspot=ThoughtSpot())
def ts_ai_stats(
    ctx: typer.Context,
    syncer: Syncer = typer.Option(
        ...,
        click_type=custom_types.Syncer(models=[models.AIStats]),
        help="protocol and path for options to pass to the syncer",
        rich_help_panel="Syncer Options",
    ),
    from_date: custom_types.Date = typer.Option(..., help="inclusive lower bound of rows to select from TS: BI Server"),
    to_date: custom_types.Date = typer.Option(..., help="inclusive upper bound of rows to select from TS: BI Server"),
    org_override: str = typer.Option(None, "--org", help="The Org to switch to before performing actions."),
    compact: bool = typer.Option(True, "--compact / --full", help="If compact, add  [User Action] != {null} 'invalid'"),
) -> _types.ExitCode:
    """
    Extract query performance metrics for each query made against an external database

    To extract one day of data, set [b cyan]--from-date[/] and [b cyan]--to-date[/] to the same value.

    Fields extracted from TS: AI and BI Stats

    -----------------------------------------------------------------------------------------
    | Answer Session ID | Is System | Average System Latency (Overall) | Impressions      |
    -----------------------------------------------------------------------------------------
    | Connection         | Connection ID | DB Auth Type          | Average Query Latency (External) |
    -----------------------------------------------------------------------------------------
    | DB Type            | Error Message | External DB Query ID  | Is Billable     |
    -----------------------------------------------------------------------------------------
    | Model              | Model ID      | Object                | Object ID       |
    -----------------------------------------------------------------------------------------
    | Object Subtype     | Object Type   | Org                   | Org ID          |
    -----------------------------------------------------------------------------------------
    | Queries            | DB End Time   | Query Errors          | DB Start Time   |
    -----------------------------------------------------------------------------------------
    | Query Status       | SQL Query     | ThoughtSpot Query ID  | TS Query Start  |
    -----------------------------------------------------------------------------------------
    | Total Credits      | Total Query Rows Fetched | Trace ID     | User            |
    -----------------------------------------------------------------------------------------
    | User Action        | Actions       | Active Users          | User Display Name|
    -----------------------------------------------------------------------------------------
    | User ID            | Visualization ID |                |                 |
    -----------------------------------------------------------------------------------------

    """
    assert isinstance(from_date, dt.date), f"Could not coerce from_date '{from_date}' to a date."
    assert isinstance(to_date, dt.date), f"Could not coerce to_date '{to_date}' to a date."
    ts = ctx.obj.thoughtspot

    CLUSTER_UUID = ts.session_context.thoughtspot.cluster_id

    TZ_UTC = zoneinfo.ZoneInfo("UTC")
    TS_AI_TIMEZONE = TZ_UTC if ts.session_context.thoughtspot.is_cloud else ts.session_context.thoughtspot.timezone

    if syncer.protocol == "falcon":
        log.error("Falcon Syncer is not supported for TS: AI Server reflection.")
        models.AIStats.__table__.drop(syncer.engine)
        return 1

    if (to_date - from_date) > dt.timedelta(days=31):  # type: ignore[operator]
        log.warning("Due to how the Search API functions, it's recommended to request no more than 1 month at a time.")

    # DEV NOTE: @boonhapus
    # As of 9.10.0.cl , TS: BI Server only resides in the Primary Org(0), so switch to it
    if ts.session_context.thoughtspot.is_orgs_enabled:
        ts.switch_org(org_id=0)

    if org_override is not None:
        c = workflows.metadata.fetch_one(identifier=org_override, metadata_type="ORG", attr_path="id", http=ts.api)
        _ = utils.run_sync(c)
        org_override = _

    SEARCH_DATA_DATE_FMT = "%m/%d/%Y"
    SEARCH_TOKENS = (
        "[DB Start Time] [DB Start Time].detailed [DB End Time] [DB End Time].detailed [Org] "
        "[Query Status] [Connection] [User] [Query Rows Fetched] "
        "[ThoughtSpot Query ID] [Is Billable] [TS Query Start Time] "
        "[TS Query Start Time].detailed [User Action] [Is System] "
        "[Visualization ID] [Query ID] [Query Latency (External)] "
        "[User ID] [Org ID] [Credits] [Impressions] "
        "[Queries] [Query Errors] [System Latency (Overall)] "
        "[Actions] [Active Users] [Answer Session ID] [Connection ID] "
        "[DB Auth Type] [DB Type] [Error Message] [Model] "
        "[Model ID] [Object ID] [Object Subtype] [Object Type] [Query SQL] "
        "[User Display Name] [Trace ID] "
        "[TS Query Start Time].detailed [TS Query Start Time] != 'today'"
        # FOR DATA QUALITY PURPOSES
        # CONDITIONALS BASED ON CLI OPTIONS OR ENVIRONMENT
        + ("" if not compact else " [user action] != [user action].invalid [user action].{null}")
        + ("" if from_date is None else f" [TS Query Start Time] >= '{from_date.strftime(SEARCH_DATA_DATE_FMT)}'")
        + ("" if to_date is None else f" [TS Query Start Time] <= '{to_date.strftime(SEARCH_DATA_DATE_FMT)}'")
        + ("" if not ts.session_context.thoughtspot.is_orgs_enabled else " [org id]")
        + ("" if org_override is None else f" [org id] = {org_override}")
        # PAGES ONLY LINE UP WHEN THE ROWS ARE IN A STABLE ORDER, SEE workflows.search
        + " sort by [ThoughtSpot Query ID]"
    )

    TOOL_TASKS = [
        px.WorkTask(id="SEARCH", description="Fetching data from ThoughtSpot"),
        px.WorkTask(id="CLEAN", description="Transforming API results"),
        px.WorkTask(id="DUMP_DATA", description=f"Sending data to {syncer.name}"),
    ]

    with px.WorkTracker("Fetching TS: AI and BI Stats", tasks=TOOL_TASKS) as tracker:
        with tracker["SEARCH"]:
            c = workflows.search(
                worksheet="TS: AI and BI Stats", query=SEARCH_TOKENS, timezone=TS_AI_TIMEZONE, http=ts.api
            )
            _ = utils.run_sync(c)

        with tracker["CLEAN"]:
            d = api_transformer.ts_ai_stats(data=_, cluster=CLUSTER_UUID)

        with tracker["DUMP_DATA"]:
            syncer.dump("ts_ai_stats", data=d)

    return 0
