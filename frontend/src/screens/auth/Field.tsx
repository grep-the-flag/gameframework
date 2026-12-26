import { useId } from "react";

// A labelled text input, with the message of its refusal beside it and the field marked invalid
// for assistive technology (`ui-mocks/player-auth.html`, the form fields). The value is the
// person's own typing: no rule of the client's is applied to it (inventory ruling F8).
export function Field({
  label,
  value,
  onChange,
  type = "text",
  error = null,
  mono = false,
  autoComplete,
  readOnly = false,
}: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  type?: "text" | "password";
  error?: string | null;
  mono?: boolean;
  autoComplete?: string;
  readOnly?: boolean;
}) {
  const id = useId();
  const messageId = `${id}-message`;
  return (
    <div className="mb-3">
      <label htmlFor={id} className="mb-1 block text-sm font-medium">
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
        aria-describedby={error === null ? undefined : messageId}
        className={`w-full rounded-md border border-input bg-background px-3 py-2 text-sm aria-invalid:border-destructive ${mono ? "font-mono" : ""}`}
      />
      {error !== null && (
        <p id={messageId} className="mt-1 text-sm font-medium text-foreground">
          {error}
        </p>
      )}
    </div>
  );
}
