import { defineRailway, github, project, service } from "railway/iac";
// This repository manages only its own resources in the environment. Other
// repositories export their own partial name.
// See https://docs.railway.com/infrastructure-as-code#multi-repo-projects
export const partial = "worker";
export default defineRailway(() => {
  const worker = service("worker", {
    source: github("ostapenko858-wq/jak-moyka", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE" },
    start: "python bot.py",
    replicas: { "sfo": 1 },
  });

  return project("striking-perception", {
    variables: { managed: false },
    resources: [worker],
  });
});
