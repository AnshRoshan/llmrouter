"""Make two local routing decisions for the same session."""

from llmrouter import Message, Router, RoutingRequest, WorkloadClass


def main() -> None:
    router = Router.pure()
    for text in ("How do I reset my password?", "What if I no longer have the email?"):
        request = RoutingRequest(
            messages=(Message("system", "You are a support assistant."), Message("user", text)),
            workload=WorkloadClass.CHAT,
            session_id="example-support-session",
        )
        decision = router.decide(request)
        print(f"{decision.model_id} via {decision.backend_id}; reused session: {decision.reused_session}")
        router.note_decision(request, decision)


if __name__ == "__main__":
    main()
