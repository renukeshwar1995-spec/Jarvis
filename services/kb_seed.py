"""Starter knowledge-base entries: Jarvis's own how-to / FAQ, written from what the code actually does.

Loaded from /admin/knowledge ("Load starter entries") as DRAFTS (disabled) so an editor reviews and enables them.
Loading never overwrites an entry that already exists (matched by entry_id), so edits made on the page are safe.

Deliberately NOT here: HR policy, holidays, leave, pay, benefits, or links to Workday / People Services / HR portals.
Those vary by country and change over time - add them on the admin page with a verified official link, a scope and a
valid-until date, or leave them to the live Microsoft 365 search.
"""
from __future__ import annotations

import os

# Owner / support contact for the starter entries (KB_OWNER_EMAIL, else LOCAL_USER_EMAIL, in .env).
OWNER = (os.environ.get("KB_OWNER_EMAIL") or os.environ.get("LOCAL_USER_EMAIL") or "me@example.com").strip()

STARTER_ENTRIES: list[dict] = [
    {
        "entry_id": "starter-what-is-jarvis",
        "question": "What is Jarvis?",
        "answer": "Jarvis is a personal AI assistant for associates. You can chat or talk to it, get a Daily "
                  "Briefing of your meetings and mail, triage your inbox into Urgent, Action and FYI, draft replies, "
                  "run one-click skills from the Skill Library, keep a Task Board, save routines you run on demand, "
                  "and ask company questions that it answers from your own Microsoft 365 with sources. It is "
                  "read-only by default: nothing is sent, booked or changed without your click.",
        "keywords": "what is jarvis, what can jarvis do, what can you do, who are you, about jarvis",
    },
    {
        "entry_id": "starter-voice-start",
        "question": "How do I talk to Jarvis by voice?",
        "answer": "Click the arc reactor or press Alt+J. Jarvis listens, acts, answers aloud, then listens again, so "
                  "you can keep talking. Voice mode goes to sleep after 30 seconds of silence, or when you say "
                  "goodbye in any wording, such as \"that's all\", \"I'm done\" or \"bye\". Press Alt+J again to end "
                  "it at once. Speech recognition is done by your browser: if Edge can't reach its speech service on "
                  "your network, use Google Chrome for voice, or type instead.",
        "keywords": "voice mode, voice, talk to jarvis, speak to jarvis, microphone, alt j, conversation mode",
    },
    {
        "entry_id": "starter-voice-stop",
        "question": "How do I stop or interrupt Jarvis while he is speaking?",
        "answer": "Say \"stop\", \"wait\", \"hold on\", \"pause\", \"quiet\", \"cancel\" or \"never mind\" and Jarvis "
                  "stops talking immediately. You can also just start a new instruction of three words or more: it "
                  "cuts him off and he acts on what you said, so \"stop, open triage\" opens Inbox Triage. To end "
                  "voice mode, say \"that's all\" or \"bye\", or press Alt+J.",
        "keywords": "stop jarvis, stop talking, stop speaking, interrupt, cut him off, be quiet, pause jarvis, "
                    "make jarvis stop",
    },
    {
        "entry_id": "starter-voice-commands",
        "question": "What can I say to Jarvis in voice mode?",
        "answer": "You can navigate (\"open triage\", \"go to my tasks\", \"go back\", \"scroll down\"), ask him to "
                  "triage your inbox, read your briefing or refresh, draft a reply to a triaged email or mark it "
                  "read, run a saved routine and save the result to Excel, add or complete a task, open a skill, "
                  "dictate its fields and run it, or ask any question. Anything that changes data, such as marking "
                  "mail read, running a routine, saving to Excel or changing a task, is read back first: Jarvis asks "
                  "\"Shall I go ahead?\" and waits for your spoken yes.",
        "keywords": "voice commands, what can i say, what can i ask, spoken commands, voice shortcuts",
    },
    {
        "entry_id": "starter-triage",
        "question": "What does Inbox Triage do?",
        "answer": "Inbox Triage reads your unread email and sorts it into Urgent, Action and FYI, with a short "
                  "summary and a suggested next step for each. From a triaged email you can generate a reply draft "
                  "and, once you approve it, save it to your Outlook Drafts to review and send yourself, or mark "
                  "the email read. Approval emails show their review or approve links as buttons that open the "
                  "request in its own system.",
        "keywords": "inbox triage, triage, urgent action fyi, sort my email, sort emails",
    },
    {
        "entry_id": "starter-briefing",
        "question": "What is the Daily Briefing?",
        "answer": "The Daily Briefing is your day at a glance from Microsoft 365: today's meetings and your next "
                  "one, unread mail, recent Teams chats, open tasks, your routines and how much focus time is left. "
                  "Jarvis also writes a short summary of the three things that matter most. In voice mode, say "
                  "\"read my briefing\".",
        "keywords": "daily briefing, morning briefing, briefing",
    },
    {
        "entry_id": "starter-routines",
        "question": "What are routines and how do I run one?",
        "answer": "A routine is a saved instruction in plain English, for example \"capture all change requests from "
                  "last week's emails\". Create one under Autonomy, New routine. When you run it, Jarvis searches "
                  "your own mailbox for matching emails and applies the instruction to them. Routines run only when "
                  "you click Run now or ask by voice; nothing runs in the background. You can give a routine a "
                  "schedule such as \"Wednesdays 10:45\" and Jarvis reminds you when it's due. Results can be saved "
                  "to an Excel file in the Jarvis folder of your OneDrive.",
        "keywords": "routine, routines, run a routine, new routine, saved routine, export to excel, save to excel",
    },
    {
        "entry_id": "starter-autonomy",
        "question": "What are the Jarvis autonomy levels?",
        "answer": "Level 1, Reactive: you ask and Jarvis does it, through chat, voice and skills. Level 2, Proactive: "
                  "saved routines; Jarvis reminds you when one is due and runs it when you click Run now. Level 3, "
                  "Autonomous: routines that run unattended. Level 3 is coming later and needs the platform's "
                  "scheduler; today Jarvis works at level 2.",
        "keywords": "autonomy, autonomy levels, autonomous, proactive, reactive, level 3",
    },
    {
        "entry_id": "starter-skills",
        "question": "What is the Skill Library?",
        "answer": "The Skill Library has one-click tools for common work. Home Office: Meeting Follow-Through, Weekly "
                  "Status Report and Variance Commentary. Store: Shift Morning Briefing, Incident or Maintenance "
                  "Ticket, and Floor Assist and Translate. Supply Chain: Pre-Shift Dock Plan, Trailer Exception "
                  "Handler and ASN Discrepancy Claim. Fill in the form and run it, or by voice say \"open the "
                  "incident ticket skill\", dictate the fields, then say \"run it\". For every team, Create Jira "
                  "Ticket turns a plain-words description into a real Jira ticket: pick the project and ticket type, "
                  "let Jarvis draft it, check the mandatory fields, then click Create in Jira. It is created only "
                  "when you click, and not by voice.",
        "keywords": "skill library, skills, list of skills, available skills, one click tools, jira ticket, create jira",
    },
    {
        "entry_id": "starter-tasks",
        "question": "How do I use the Task Board?",
        "answer": "The Task Board is your private to-do list in Jarvis. Add a task, tick it off when it's done, or "
                  "ask by voice, for example \"add a task to review the forecast\"; Jarvis confirms before adding "
                  "or changing anything. Open tasks also appear in your Daily Briefing.",
        "keywords": "task board, add a task, to do list, todo list, complete a task",
    },
    {
        "entry_id": "starter-audit",
        "question": "What is the Audit Trail?",
        "answer": "The Audit Trail is your own log of what Jarvis did for you, such as triage runs, actions you "
                  "approved and routines you ran, each with a timestamp, the intent and whether you approved it. "
                  "Only you see your trail.",
        "keywords": "audit trail, audit log, activity log, history of actions",
    },
    {
        "entry_id": "starter-privacy",
        "question": "Who can see my Jarvis data and how is it stored?",
        "answer": "Your Jarvis memory, conversations, tasks, routines and audit trail are scoped to your identity and "
                  "never shared with other associates. They are kept in a local database file on the machine running Jarvis. "
                  "Jarvis reads your Microsoft 365 with your own access through Microsoft Graph, "
                  "and never uses your personal OneDrive files to answer company questions. Excel exports go to "
                  "the Jarvis folder in your own OneDrive. AI requests go only to the LLM provider configured in "
                  "Jarvis's settings.",
        "keywords": "privacy, my data, data stored, where is my data, who can see, is it secure, data security",
    },
    {
        "entry_id": "starter-connect-m365",
        "question": "How do I connect my Microsoft account to Jarvis?",
        "answer": "Click Connect in the sidebar and sign in with your Microsoft account; if Jarvis says your "
                  "connection expired, click Reconnect. Until you connect, Jarvis shows sample data and can't read "
                  "your mail and calendar or search company SharePoint for you.",
        "keywords": "connect microsoft, connect outlook, reconnect, microsoft 365, sample data, demo data",
    },
    {
        "entry_id": "starter-company-questions",
        "question": "How does Jarvis answer company questions like holidays or policies?",
        "answer": "For company questions Jarvis searches your Outlook mail and the company SharePoint and Teams sites "
                  "you can access, reads the best matches, and answers only from them with numbered sources and "
                  "links. It prefers official sources that match your location and says so when sources are for "
                  "another location. If it can't find an answer it tells you, rather than guessing, and points you "
                  "to HR or People Services.",
        "keywords": "company questions, how do you find answers, where do answers come from, sources, policy search",
    },
    {
        "entry_id": "starter-approvals",
        "question": "Can Jarvis approve requests in Workday, ServiceNow or Concur for me?",
        "answer": "No. Jarvis never approves anything on your behalf. Approval emails in Inbox Triage show their "
                  "review or approve links as buttons; the link opens the request in Workday, ServiceNow, Concur or "
                  "the relevant system, where you approve it under your own sign-in.",
        "keywords": "approve on my behalf, approve requests, can jarvis approve, approval links",
    },
    {
        "entry_id": "starter-support",
        "question": "Who do I contact about Jarvis or to report a problem?",
        "answer": f"For questions, problems or feedback about Jarvis, contact {OWNER}.",
        "keywords": "contact, support, report a problem, report a bug, feedback, jarvis support, who owns jarvis",
    },
]

for _e in STARTER_ENTRIES:
    _e.setdefault("kind", "faq")
    _e.setdefault("owner", OWNER)
