import type { GateResult } from "../api/types";

interface GateListProps {
  results: GateResult[];
  title: string;
  testId?: string;
}

/** Gate results inline: blocking failures red, advisory flags amber, passes green. */
export function GateList({ results, title, testId }: GateListProps) {
  if (results.length === 0) {
    return null;
  }
  return (
    <div className="gates" data-testid={testId}>
      <h3>{title}</h3>
      <ul className="gate-list">
        {results.map((result) => {
          const state = result.passed ? "pass" : result.tier === "blocking" ? "blocking" : "advisory";
          const word = result.passed ? "Passed" : result.tier === "blocking" ? "Blocking" : "Advisory";
          return (
            <li
              key={result.gate}
              className={`gate gate-${state}`}
              data-gate={result.gate}
              data-state={state}
            >
              <span className="gate-state">{word}</span>
              <span className="gate-label">{result.label}</span>
              {result.details && result.details.length > 0 && (
                <ul className="gate-details">
                  {result.details.map((detail, index) => (
                    <li key={index}>{detail}</li>
                  ))}
                </ul>
              )}
            </li>
          );
        })}
      </ul>
    </div>
  );
}
