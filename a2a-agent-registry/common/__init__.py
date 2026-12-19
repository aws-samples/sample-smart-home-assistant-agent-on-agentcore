"""Shared code for the sample A2A agents.

- agents: the agent roster (names, slugs) — one definition,
  imported by deploy / teardown / demo_reset / smoke_test.
- server: assembles the Strands agent behind AgentCore's A2A app, rebuilds tools
  per request from the verified caller, and enforces the skill grant.
- user_identity: verifies the access token the A2A gateway derived for the end
  user (signature via JWKS, issuer, expiry, token_use, audience, exchange client).
- card: AgentCard JSON rendering helpers.
"""
