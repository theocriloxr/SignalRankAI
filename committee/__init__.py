"""VOTE: a 12-role research committee for simulated trade candidates (see committee/README.md).

Simulation and shadow review only. It never holds keys, signs or broadcasts transactions, or
places orders. Inside SignalRank it records its votes next to every signal (COMMITTEE_MODE=shadow,
the default) and changes nothing unless the operator sets COMMITTEE_MODE=enforce.
"""
from committee.aggregate import evaluate
from committee.config import DEFAULT, CommitteeConfig
from committee.models import Candidate, Decision, RoleVote, SocialPost, Vote

__all__ = ["evaluate", "DEFAULT", "CommitteeConfig", "Candidate", "Decision", "RoleVote", "SocialPost", "Vote"]
