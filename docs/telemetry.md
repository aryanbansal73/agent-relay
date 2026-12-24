# See timings and token use in Grafana or another tool

The hub already keeps a trace of every task: submitted, planned, approved, claimed, finished, with times. It can send these to an [OpenTelemetry](https://opentelemetry.io) collector, so you can chart them in Grafana, Jaeger or anything else that takes OTLP. This is off unless you turn it on.

```sh
python -m relay --state .relay serve --otlp-endpoint http://127.0.0.1:4318
```

To try it, one container holds a collector, storage and Grafana. Open <http://127.0.0.1:3000>, then Explore and Tempo:

```sh
docker run --rm -p 127.0.0.1:3000:3000 -p 127.0.0.1:4318:4318 grafana/otel-lgtm
```

If the collector needs a token, put it in the environment, never in the URL: `OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer%20TOKEN"`.

## What is sent

| Sent | Never sent |
| --- | --- |
| Task ID, step, start and end time | The task's text, project or plan |
| Machine name, agent, effort level | Output, patches, comments |
| Input and output tokens, estimated cost | People, account names, tokens and keys |
| Outcome, or the kind of failure | Error messages |

- A collector on another machine must use `https`.
- Only spans from after you first turned it on are sent. If the collector is away, they wait and are sent later. Tasks never wait for it.
- Token counts for Claude leave out cached input, while Codex includes it, until the worker's token fix is installed. Compare the two with care.
