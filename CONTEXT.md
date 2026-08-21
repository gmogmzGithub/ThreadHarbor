# ThreadHarbor

ThreadHarbor is a self-hosted runtime for building guarded, multi-agent
integrations around a conversation transport. This glossary keeps the product
language focused on reusable integration infrastructure rather than any one
organization, support operation, or vendor.

## Runtime concepts

**Thread**:
A conversation rooted at one inbound message and its replies. A thread is the
unit of context, routing, durable state, and user-visible completion.
_Avoid_: Ticket, case

**Role**:
A named operating mode with its own instructions, model policy, route choices,
and authorized tools. A role describes what the runtime may do in a thread; it
does not identify a person or organization.
_Avoid_: Persona, employee

**Skill**:
Reusable domain guidance and reference material that can be attached to a role
or channel. A skill informs decisions but does not grant authorization by
itself.
_Avoid_: Plugin, prompt fragment

**Adapter**:
A boundary around an external system or transport, such as Slack, Jira, Git
hosting, or an MCP server. An adapter owns translation and failure handling;
the runtime remains responsible for routing and authorization.
_Avoid_: Integration tool, connector script

**Tool**:
A registered, callable capability exposed to a role through the guarded tool
bus. A tool is an authorization surface, not merely a convenience function.
_Avoid_: Function, action

## Deployment concepts

**Channel configuration**:
The deployment-owned policy for a conversation space: its identity, routing
profile, owners, skills, and optional triggers. It is configuration, not a
hard-coded product department.
_Avoid_: Team channel, support queue

**Integration bridge**:
An optional local MCP proxy that exposes explicitly granted external
capabilities to selected roles. It is disabled by default and must never be
treated as an ambient source of authority.
_Avoid_: Internal bridge, corporate bridge

**Maintainer**:
A human who owns a ThreadHarbor deployment or repository-level decision. A
maintainer is a deployment concept and must not be encoded as a fixed person,
company, or private identity in the project.
_Avoid_: Operator identity, approver

**Completion**:
The user-visible terminal state of a thread: completed, explicitly queued, or
handed to a named owner. A hidden model response is not completion.
_Avoid_: Model response, successful call
