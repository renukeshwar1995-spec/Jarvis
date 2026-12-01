"""Labelled sample data used when the associate hasn't connected Microsoft 365.

Lets every associate explore Jarvis immediately (blueprint §6.3 — "mock test
against sample inbox payloads"). The UI shows a DEMO badge whenever these are used.
"""
from datetime import datetime, timedelta, timezone


def _iso(h: int, m: int = 0) -> str:
    d = datetime.now(timezone.utc).replace(hour=h, minute=m, second=0, microsecond=0)
    return d.strftime("%Y-%m-%dT%H:%M:%S")


def emails(manager_email: str | None = None) -> list[dict]:
    mgr = manager_email or "manager@contoso.com"
    return [
        {"id": "demo-1", "subject": "ACTION REQUIRED: Q3 variance report before Friday", "from": f"Your Manager <{mgr}>",
         "from_name": "Your Manager", "received": _iso(7, 12), "importance": "high",
         "body": "Please send the Q3 variance analysis with commentary on the top 5 SKUs by Friday EOD. Leadership review is Monday."},
        {"id": "demo-2b", "subject": "RE: Escalation: Store 2280 OSA dropped to 91%", "from": "Store 2280 Manager <s2280@contoso.com>",
         "from_name": "Store 2280 Manager", "received": _iso(6, 58), "importance": "high",
         "body": "Update: the overnight truck was 6 hours late. OSA is back to 94% after the morning stock; still need the recovery plan."},
        {"id": "demo-2", "subject": "Escalation: Store 2280 OSA dropped to 91%", "from": "Ops Escalations <ops@contoso.com>",
         "from_name": "Ops Escalations", "received": _iso(6, 40), "importance": "high",
         "body": "On-shelf availability in Grocery fell overnight. Need a root cause and a recovery plan by noon."},
        {"id": "demo-3", "subject": "PR review: pricing-engine #482", "from": "GitHub <noreply@github.com>",
         "from_name": "GitHub", "received": _iso(5, 55), "importance": "normal",
         "body": "You were requested as a reviewer on 'Add markdown cadence rules'.",
         "html": '<p>Review requested.</p><a href="https://github.com/contoso/pricing-engine/pull/482">View pull request</a>'},
        {"id": "demo-4", "subject": "Approval needed: travel request for Seattle offsite", "from": "Concur <concur@contoso.com>",
         "from_name": "Concur", "received": _iso(5, 20), "importance": "normal",
         "body": "A travel request awaits your approval. Deadline: tomorrow.",
         "html": '<p>A travel request awaits your approval.</p><a href="https://www.concursolutions.com/approvals/req/TR-88213">Review request</a>'},
        {"id": "demo-7", "subject": "RITM0123456 is waiting for your approval", "from": "ServiceNow <contoso@service-now.com>",
         "from_name": "ServiceNow", "received": _iso(5, 10), "importance": "normal",
         "body": "Requested item RITM0123456: Laptop replacement for a team member. Your approval is required.",
         "html": '<p>RITM0123456 requires your approval.</p>'
                 '<a href="mailto:contoso@service-now.com?subject=Re:RITM0123456%20-%20approve">Click here to approve RITM0123456</a> '
                 '<a href="mailto:contoso@service-now.com?subject=Re:RITM0123456%20-%20reject">Click here to reject RITM0123456</a> '
                 '<a href="https://contoso.service-now.com/sysapproval_approver.do?sys_id=demo">View the approval</a> '
                 '<a href="https://contoso.service-now.com/unsubscribe">Unsubscribe</a>'},
        {"id": "demo-8", "subject": "Workday: Time off request from a direct report", "from": "Workday <workday@myworkday.com>",
         "from_name": "Workday", "received": _iso(5, 0), "importance": "normal",
         "body": "A time off request (2 days) is awaiting your action in Workday.",
         "html": '<p>Time off request awaiting your action.</p><a href="https://wd5.myworkday.com/contoso/d/inst/15$158872/demo.htmld">Take action in Workday</a>'},
        {"id": "demo-5", "subject": "Contoso Tech Weekly Newsletter", "from": "GT Comms <comms@contoso.com>",
         "from_name": "GT Comms", "received": _iso(4, 0), "importance": "low",
         "body": "This week: AI Launchpad hits 1,000 apps, new associate discounts, and the Sparky roadmap."},
        {"id": "demo-6", "subject": "Lunch & Learn: Prompt engineering basics", "from": "Learning <learning@contoso.com>",
         "from_name": "Learning", "received": _iso(3, 30), "importance": "low",
         "body": "Join us Thursday at noon for a hands-on session."},
    ]


def events() -> list[dict]:
    evs = [
        {"id": "e1", "subject": "Daily stand-up", "start": _iso(9, 0), "end": _iso(9, 15), "location": "Teams",
         "organizer": "Team Lead", "online": True},
        {"id": "e2", "subject": "Q3 variance review prep", "start": _iso(10, 30), "end": _iso(11, 30),
         "location": "Seattle — Room 4B", "organizer": "Finance", "online": False},
        {"id": "e3", "subject": "1:1 with manager", "start": _iso(14, 0), "end": _iso(14, 30), "location": "Teams",
         "organizer": "Your Manager", "online": True},
        {"id": "e4", "subject": "Supplier sync — Fresh", "start": _iso(16, 0), "end": _iso(16, 45), "location": "Teams",
         "organizer": "Merch", "online": True},
    ]
    for e in evs:
        e.setdefault("all_day", False); e.setdefault("show_as", "busy")
    return evs


def chats() -> list[dict]:
    return [
        {"id": "c1", "topic": "Pricing squad", "from": "Priya", "preview": "Can someone confirm the markdown file landed?",
         "at": _iso(8, 5)},
        {"id": "c2", "topic": "Your Manager", "from": "Your Manager", "preview": "Got 5 mins before stand-up?", "at": _iso(8, 40)},
    ]
