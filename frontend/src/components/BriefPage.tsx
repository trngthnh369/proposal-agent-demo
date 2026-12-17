import { useEffect, useId, useState, type FormEvent } from "react";

import { api, describeError } from "../api/client";
import type { Fault, Meta, Sample } from "../api/types";
import { navigate } from "../lib/router";

const FAULTS: { value: Fault; label: string }[] = [
  { value: "invalid_json_first", label: "Invalid JSON on the first attempt (retried)" },
  { value: "invalid_json_always", label: "Invalid JSON on every attempt (run fails)" },
  { value: "hours_out_of_range", label: "One line item outside the library hours range" },
  { value: "empty_draft", label: "Empty draft (no scope or line items)" },
];

interface BriefPageProps {
  meta: Meta;
}

export function BriefPage({ meta }: BriefPageProps) {
  const [samples, setSamples] = useState<Sample[]>([]);
  const [sampleId, setSampleId] = useState("");
  const [brief, setBrief] = useState("");
  const [fault, setFault] = useState<Fault | "">("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const ids = { sample: useId(), brief: useId(), count: useId(), fault: useId() };
  const mock = meta.mode === "mock";

  useEffect(() => {
    const controller = new AbortController();
    api
      .samples(controller.signal)
      .then(setSamples)
      .catch(() => {
        if (!controller.signal.aborted) {
          setError("The sample briefs could not be loaded.");
        }
      });
    return () => controller.abort();
  }, []);

  const length = brief.trim().length;
  const tooShort = length < meta.brief_min_chars;
  const tooLong = length > meta.brief_max_chars;

  const pickSample = (id: string) => {
    setSampleId(id);
    const sample = samples.find((s) => s.id === id);
    if (sample) {
      setBrief(sample.text);
    }
  };

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (tooShort || tooLong || submitting) {
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      const created = await api.createRun(brief, mock && fault ? fault : null);
      navigate(`/runs/${encodeURIComponent(created.run_id)}`);
    } catch (err) {
      setError(describeError(err));
      setSubmitting(false);
    }
  };

  return (
    <section aria-labelledby="brief-heading" className="panel">
      <h1 id="brief-heading">New proposal</h1>
      <p className="muted">
        Paste a client brief or pick a sample. The agent retrieves similar past proposals, drafts
        a proposal and quote, checks it, and waits for your review.
      </p>
      <form onSubmit={submit} className="brief-form">
        <label htmlFor={ids.sample}>Sample brief</label>
        <select id={ids.sample} value={sampleId} onChange={(e) => pickSample(e.target.value)}>
          <option value="">Choose a sample...</option>
          {samples.map((sample) => (
            <option key={sample.id} value={sample.id}>
              {sample.title}
            </option>
          ))}
        </select>

        <label htmlFor={ids.brief}>Client brief</label>
        <textarea
          id={ids.brief}
          value={brief}
          rows={10}
          onChange={(e) => setBrief(e.target.value)}
          aria-describedby={ids.count}
          aria-invalid={length > 0 && (tooShort || tooLong)}
        />
        <p id={ids.count} className={tooLong ? "field-error" : "muted"}>
          {length.toLocaleString("en-US")} / {meta.brief_max_chars.toLocaleString("en-US")}{" "}
          characters (at least {meta.brief_min_chars})
        </p>

        {mock && (
          <>
            <label htmlFor={ids.fault}>Demo fault (mock mode only)</label>
            <select
              id={ids.fault}
              value={fault}
              onChange={(e) => setFault(e.target.value as Fault | "")}
            >
              <option value="">None</option>
              {FAULTS.map((f) => (
                <option key={f.value} value={f.value}>
                  {f.label}
                </option>
              ))}
            </select>
          </>
        )}

        {error && (
          <p role="alert" className="notice notice-error">
            {error}
          </p>
        )}
        <div className="actions">
          <button type="submit" className="primary" disabled={tooShort || tooLong || submitting}>
            {submitting ? "Starting..." : "Draft proposal"}
          </button>
        </div>
      </form>
    </section>
  );
}
