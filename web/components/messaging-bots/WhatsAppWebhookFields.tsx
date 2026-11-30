"use client";

import { useState } from "react";
import { Check, Copy, RefreshCw } from "lucide-react";

/** A random verify token: 32 URL-safe characters from the browser's secure random source. */
export function generateVerifyToken(): string {
  const bytes = new Uint8Array(24);
  crypto.getRandomValues(bytes);
  return btoa(String.fromCharCode(...bytes))
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

/** The full callback URL Meta must call, from the path the API gives for a bot. */
export function callbackUrl(path: string): string {
  const base =
    process.env.NEXT_PUBLIC_API_URL || (typeof window !== "undefined" ? window.location.origin : "");
  return `${base.replace(/\/+$/, "")}${path}`;
}

export function CopyButton({ value, label }: { value: string; label: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      type="button"
      disabled={!value}
      onClick={async () => {
        await navigator.clipboard.writeText(value);
        setCopied(true);
        setTimeout(() => setCopied(false), 1500);
      }}
      className="inline-flex shrink-0 items-center gap-1.5 rounded-[0.9rem] border border-black/10 bg-white px-3 py-2 text-xs font-semibold text-ink-soft transition-colors hover:text-ink disabled:opacity-50"
      aria-label={label}
      title={label}
    >
      {copied ? <Check size={14} /> : <Copy size={14} />}
      {copied ? "Copied" : "Copy"}
    </button>
  );
}

/** Verify token input with Generate and Copy buttons. */
export function VerifyTokenInput({
  id,
  value,
  onChange,
  inputClassName,
}: {
  id: string;
  value: string;
  onChange: (value: string) => void;
  inputClassName: string;
}) {
  return (
    <div className="flex gap-2">
      <input
        type="text"
        id={id}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        className={`${inputClassName} font-mono`}
        placeholder="Click Generate, or type your own"
        autoComplete="off"
      />
      <button
        type="button"
        onClick={() => onChange(generateVerifyToken())}
        className="inline-flex shrink-0 items-center gap-1.5 rounded-[0.9rem] border border-black/10 bg-white px-3 py-2 text-xs font-semibold text-ink-soft transition-colors hover:text-ink"
      >
        <RefreshCw size={14} />
        Generate
      </button>
      <CopyButton value={value} label="Copy verify token" />
    </div>
  );
}

/** What to paste into Meta's webhook settings for one bot. */
export function WebhookSetupBox({ path, verifyToken }: { path: string; verifyToken: string }) {
  const url = callbackUrl(path);
  return (
    <div className="space-y-3 rounded-[1.35rem] border border-sky-wash bg-leaf-wash p-4">
      <div>
        <h3 className="text-sm font-semibold text-steel">Webhook for Meta</h3>
        <p className="mt-1 text-xs text-steel">
          In your Meta app, open WhatsApp → Configuration → Webhook → Edit, paste these two values, click Verify
          and save, then subscribe to the <span className="font-semibold">messages</span> field.
        </p>
      </div>
      <div>
        <p className="mb-1 text-xs font-semibold text-steel">Callback URL (this bot only)</p>
        <div className="flex gap-2">
          <code className="block flex-1 overflow-x-auto whitespace-nowrap rounded-[1rem] border border-sky-wash bg-white px-3 py-2.5 text-xs text-ink">
            {url}
          </code>
          <CopyButton value={url} label="Copy callback URL" />
        </div>
      </div>
      <div>
        <p className="mb-1 text-xs font-semibold text-steel">Verify token</p>
        <div className="flex gap-2">
          <code className="block flex-1 overflow-x-auto whitespace-nowrap rounded-[1rem] border border-sky-wash bg-white px-3 py-2.5 text-xs text-ink">
            {verifyToken || "Not set. Generate one above and save."}
          </code>
          <CopyButton value={verifyToken} label="Copy verify token" />
        </div>
      </div>
    </div>
  );
}
