// Runs once on an empty data volume (mongo image /docker-entrypoint-initdb.d).
// Demo-only credentials on the compose network, not secrets.
// datadog: the Agent's MongoDB check and Database Monitoring (read-only roles).
db = db.getSiblingDB("admin");
db.createUser({
  user: "datadog",
  pwd: "datadog",
  roles: [
    { role: "read", db: "admin" },
    { role: "clusterMonitor", db: "admin" },
    { role: "read", db: "local" },
    { role: "read", db: "fabric" },
  ],
});
