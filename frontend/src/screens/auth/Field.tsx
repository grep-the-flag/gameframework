import { useId } from "react";

// A labelled text input, with the message of its refusal beside it and the field marked invalid
// for assistive technology (`ui-mocks/player-auth.html`, the form fields). The value is the
// person's own typing: no rule of the client's is applied to it (inventory ruling F8). `hint` says
// beforehand what the server will ask of it.
export function Field({
  label,
  value,
  onChange,
  type = "text",
  hint,
  error = null,
  mono = false,
  autoComplete,
  readOnly = false,
}: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  type?: "text" | "password";
  hint?: string;
  error?: string | null;
  mono?: boolean;
  autoComplete?: string;
  readOnly?: boolean;
}) {
  const id = useId();
  const hintId = `${id}-hint`;
  const messageId = `${id}-message`;
  const described = [hint === undefined ? null : hintId, error === null ? null : messageId].filter(Boolean).join(" ");
  return (
    <div className="mb-3">
      <label htmlFor={id} className="mb-1 block text-[13px] font-semibold">
        {label}
      </label>
      <input
        id={id}
        type={type}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        autoComplete={autoComplete}
        readOnly={readOnly}
        autoCapitalize="none"
        spellCheck={false}
        aria-invalid={error === null ? undefined : true}
        aria-describedby={described === "" ? undefined : described}
        className={`min-h-10 w-full rounded-[7px] border border-input bg-background px-3 py-[9px] text-sm aria-invalid:border-err ${mono ? "font-mono" : ""}`}
      />
      {hint !== undefined && (
        <p id={hintId} className="mt-1 text-[12.5px] text-muted-foreground">
          {hint}
        </p>
      )}
      {error !== null && (
        <p id={messageId} className="mt-1 text-[12.5px] font-semibold text-err">
          {error}
        </p>
      )}
    </div>
  );
}
