import { Message, RoutingRequest, WorkloadClass, buildEngine } from "../dist/index.js";

const engine = buildEngine();
for (const text of ["How do I reset my password?", "What if I no longer have the email?"]) {
  const request = new RoutingRequest(
    [new Message("system", "You are a support assistant."), new Message("user", text)],
    WorkloadClass.Chat,
    "example-support-session",
  );
  const decision = engine.decide(request);
  console.log(`${decision.modelId} via ${decision.backendId}; reused session: ${decision.reusedSession}`);
  engine.recordDecision(request, decision);
}
