"use client";

import { useState, useEffect } from "react";
import { useParams, useRouter } from "next/navigation";
import { ArrowLeft, AlertCircle, MessageCircle, Smartphone, CheckCircle, Unlink, ShieldCheck } from "lucide-react";
import { whatsappBotsApi } from "@/lib/api/messaging-bots";
import { getWidgets } from "@/lib/api/widgets";
import type { UpdateWhatsAppBotRequest, WhatsAppBot } from "@/types/messaging-bots";
import { VerifyTokenInput, WebhookSetupBox } from "@/components/messaging-bots/WhatsAppWebhookFields";

export default function EditWhatsAppBotPage() {
  const params = useParams();
  const router = useRouter();
  const agentName = params.agentName as string;
  const botId = params.botId as string;

  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [unlinking, setUnlinking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [bot, setBot] = useState<WhatsAppBot | null>(null);
  const [botName, setBotName] = useState("");
  const [nameError, setNameError] = useState("");
  const [justCreated, setJustCreated] = useState(false);

  useEffect(() => {
    setJustCreated(new URLSearchParams(window.location.search).get("created") === "1");
  }, []);

  // Cloud API form fields
  const [formData, setFormData] = useState<UpdateWhatsAppBotRequest>({
    bot_name: "",
    access_token: "",
    verify_token: "",
    webhook_url: "",
    is_active: true,
  });
  const [errors, setErrors] = useState<Record<string, string>>({});

  // Webhook signature and sender sign-in (secrets are never sent back: empty means "keep")
  const [widgets, setWidgets] = useState<{ widget_id: string; widget_name: string }[]>([]);
  const [appSecret, setAppSecret] = useState("");
  const [identityWidgetId, setIdentityWidgetId] = useState("");
  const [identityTokenUrl, setIdentityTokenUrl] = useState("");
  const [identityHeaderName, setIdentityHeaderName] = useState("X-Api-Key");
  const [identityHeaderValue, setIdentityHeaderValue] = useState("");

  useEffect(() => {
    const loadBot = async () => {
      try {
        const botData = await whatsappBotsApi.getBot(botId);
        setBot(botData);
        setIdentityWidgetId(botData.identity_widget_id || "");
        setIdentityTokenUrl(botData.identity_token_url || "");
        getWidgets()
          .then((list) => setWidgets(Array.isArray(list) ? list : []))
          .catch(() => setWidgets([]));
        setBotName(botData.bot_name);
        setFormData({
          bot_name: botData.bot_name,
          access_token: "",
          verify_token: botData.verify_token || "",
          webhook_url: botData.webhook_url || "",
          is_active: botData.is_active,
        });
      } catch (err: any) {
        setError(err.response?.data?.message || "Failed to load bot");
      } finally {
        setLoading(false);
      }
    };
    loadBot();
  }, [botId]);

  const handleUnlink = async () => {
    if (!confirm("Unlink this device? The bot will stop receiving messages until re-linked via QR.")) return;
    setUnlinking(true);
    setError(null);
    try {
      await whatsappBotsApi.unlinkDevice(botId);
      router.push(`/agents/${agentName}/messaging-bots`);
    } catch (err: any) {
      setError(err.response?.data?.message || "Failed to unlink device");
    } finally {
      setUnlinking(false);
    }
  };

  // Save handler for device_link bots (name only)
  const handleDeviceLinkSave = async () => {
    if (!botName.trim()) {
      setNameError("Bot name is required");
      return;
    }
    setNameError("");
    setSubmitting(true);
    setError(null);
    try {
      await whatsappBotsApi.updateBot(botId, { bot_name: botName });
      router.push(`/agents/${agentName}/messaging-bots`);
    } catch (err: any) {
      setError(err.response?.data?.message || "Failed to update bot");
    } finally {
      setSubmitting(false);
    }
  };

  // Save handler for cloud_api bots
  const handleCloudApiSubmit = async (e: { preventDefault: () => void }) => {
    e.preventDefault();
    const newErrors: Record<string, string> = {};
    if (!formData.bot_name?.trim()) newErrors.bot_name = "Bot name is required";
    setErrors(newErrors);
    if (Object.keys(newErrors).length > 0) return;

    setSubmitting(true);
    setError(null);
    try {
      const updateData: UpdateWhatsAppBotRequest = {
        ...formData,
        identity_widget_id: identityWidgetId,
        identity_token_url: identityTokenUrl.trim(),
      };
      if (!updateData.access_token) delete (updateData as any).access_token;
      if (appSecret.trim()) updateData.app_secret = appSecret.trim();
      if (identityHeaderName.trim() && identityHeaderValue.trim()) {
        updateData.identity_token_headers = { [identityHeaderName.trim()]: identityHeaderValue.trim() };
      }
      await whatsappBotsApi.updateBot(botId, updateData);
      router.push(`/agents/${agentName}/messaging-bots`);
    } catch (err: any) {
      setError(err.response?.data?.message || "Failed to update WhatsApp bot");
    } finally {
      setSubmitting(false);
    }
  };

  const handleChange = (field: keyof UpdateWhatsAppBotRequest, value: string | boolean) => {
    setFormData((prev) => ({ ...prev, [field]: value }));
    if (typeof field === "string" && errors[field]) {
      setErrors((prev) => ({ ...prev, [field]: "" }));
    }
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="motion-safe:animate-spin rounded-full h-8 w-8 border-b-2 border-azure" />
      </div>
    );
  }

  if (!bot) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="text-center">
          <AlertCircle className="mx-auto h-12 w-12 text-leaf mb-4" />
          <h3 className="text-lg font-medium text-ink">Bot not found</h3>
          <button
            onClick={() => router.push(`/agents/${agentName}/messaging-bots`)}
            className="mt-4 text-azure hover:text-azure"
          >
            Back to Messaging Bots
          </button>
        </div>
      </div>
    );
  }

  const isDeviceLink = bot.connection_type === "device_link";

  return (
    <div className="min-h-screen p-4 md:p-8">
      <div className="max-w-3xl mx-auto">
        <div className="mb-8">
          <button
            onClick={() => router.push(`/agents/${agentName}/messaging-bots`)}
            className="flex items-center text-ink-soft hover:text-ink mb-4"
          >
            <ArrowLeft size={20} className="mr-2" />
            Back to Messaging Bots
          </button>
          <div className="flex items-center gap-3">
            <div className="bg-leaf-wash p-3 rounded-lg">
              <MessageCircle className="text-leaf" size={24} />
            </div>
            <div>
              <h1 className="text-2xl md:text-3xl font-extrabold text-ink tracking-tight">Edit WhatsApp Bot</h1>
              <p className="text-ink-soft mt-1">
                {isDeviceLink ? "Device Link (QR)" : "Cloud API"} connection
              </p>
            </div>
          </div>
        </div>

        {justCreated && !isDeviceLink && (
          <div className="bg-leaf-wash border border-mint rounded-lg p-4 mb-6 flex items-start">
            <CheckCircle className="text-leaf mr-3 flex-shrink-0 mt-0.5" size={20} />
            <div>
              <h3 className="text-sm font-medium text-forest">Bot created</h3>
              <p className="text-sm text-forest mt-1">
                Copy the callback URL and verify token below into your Meta app&apos;s webhook settings. To check
                that messages really come from Meta, also save your Meta App Secret.
              </p>
            </div>
          </div>
        )}

        {error && (
          <div className="bg-blush-wash border border-blush rounded-lg p-4 mb-6 flex items-start">
            <AlertCircle className="text-danger mr-3 flex-shrink-0 mt-0.5" size={20} />
            <div>
              <h3 className="text-sm font-medium text-wine">Error</h3>
              <p className="text-sm text-danger mt-1">{error}</p>
            </div>
          </div>
        )}

        {/* ── Device Link edit view ── */}
        {isDeviceLink ? (
          <div className="bg-white rounded-lg shadow-sm p-6 space-y-6">
            {/* Connected device info */}
            <div className="flex items-center gap-4 p-4 bg-leaf-wash border border-mint rounded-lg">
              <div className="bg-leaf-wash p-3 rounded-full">
                <Smartphone className="text-leaf" size={24} />
              </div>
              <div className="flex-1">
                <div className="flex items-center gap-2">
                  <CheckCircle className="text-leaf" size={16} />
                  <span className="font-medium text-forest">Device linked</span>
                </div>
                {bot.linked_phone_number && (
                  <p className="text-sm text-forest mt-0.5">{bot.linked_phone_number}</p>
                )}
              </div>
            </div>

            {/* Bot name */}
            <div>
              <label htmlFor="bot_name" className="block text-sm font-medium text-ink-soft mb-2">
                Bot Name <span className="text-leaf">*</span>
              </label>
              <input
                type="text"
                id="bot_name"
                value={botName}
                onChange={(e) => { setBotName(e.target.value); setNameError(""); }}
                className={`w-full px-4 py-2 border rounded-lg focus:ring-2 focus:ring-azure focus:border-transparent ${
                  nameError ? "border-ink" : "border-taupe"
                }`}
              />
              {nameError && <p className="mt-1 text-sm text-danger">{nameError}</p>}
            </div>

            <div className="flex justify-between items-center pt-4 border-t">
              <button
                type="button"
                onClick={handleUnlink}
                disabled={unlinking || submitting}
                className="flex items-center gap-2 px-4 py-2 text-leaf border border-blush rounded-lg hover:bg-blush-wash transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
              >
                {unlinking ? (
                  <div className="motion-safe:animate-spin rounded-full h-4 w-4 border-b-2 border-danger" />
                ) : (
                  <Unlink size={16} />
                )}
                Unlink Device
              </button>
              <div className="flex gap-3">
                <button
                  type="button"
                  onClick={() => router.push(`/agents/${agentName}/messaging-bots`)}
                  className="px-6 py-2 border border-taupe rounded-lg text-ink-soft hover:bg-cream transition-colors"
                  disabled={submitting || unlinking}
                >
                  Cancel
                </button>
                <button
                  onClick={handleDeviceLinkSave}
                  disabled={submitting || unlinking}
                  className="px-6 py-2 bg-ink text-paper rounded-lg hover:bg-bark transition-colors disabled:opacity-50 disabled:cursor-not-allowed flex items-center gap-2"
                >
                  {submitting ? (
                    <>
                      <div className="motion-safe:animate-spin rounded-full h-4 w-4 border-b-2 border-white" />
                      Saving…
                    </>
                  ) : (
                    "Save Changes"
                  )}
                </button>
              </div>
            </div>
          </div>
        ) : (
          /* ── Cloud API edit form ── */
          <form onSubmit={handleCloudApiSubmit} className="bg-white rounded-lg shadow-sm p-6 space-y-6">
            <div>
              <label htmlFor="bot_name" className="block text-sm font-medium text-ink-soft mb-2">
                Bot Name <span className="text-leaf">*</span>
              </label>
              <input
                type="text"
                id="bot_name"
                value={formData.bot_name}
                onChange={(e) => handleChange("bot_name", e.target.value)}
                className={`w-full px-4 py-2 border rounded-lg focus:ring-2 focus:ring-azure focus:border-transparent ${
                  errors.bot_name ? "border-ink" : "border-taupe"
                }`}
              />
              {errors.bot_name && <p className="mt-1 text-sm text-danger">{errors.bot_name}</p>}
            </div>

            <div>
              <label htmlFor="access_token" className="block text-sm font-medium text-ink-soft mb-2">
                Access Token
              </label>
              <input
                type="password"
                id="access_token"
                value={formData.access_token}
                onChange={(e) => handleChange("access_token", e.target.value)}
                className="w-full px-4 py-2 border border-taupe rounded-lg focus:ring-2 focus:ring-azure focus:border-transparent"
                placeholder="Leave empty to keep current token"
              />
              <p className="mt-1 text-sm text-ink-mute">
                Leave empty to keep the existing token, or enter a new one to update
              </p>
            </div>

            <div>
              <label htmlFor="verify_token" className="block text-sm font-medium text-ink-soft mb-2">
                Verify Token
              </label>
              <VerifyTokenInput
                id="verify_token"
                value={formData.verify_token ?? ""}
                onChange={(value) => handleChange("verify_token", value)}
                inputClassName="w-full px-4 py-2 border border-taupe rounded-lg focus:ring-2 focus:ring-azure focus:border-transparent"
              />
              <p className="mt-1 text-sm text-ink-mute">
                Meta must be given the same token. If you generate a new one, save, then update it in Meta too.
              </p>
            </div>

            {bot.callback_path && (
              <WebhookSetupBox path={bot.callback_path} verifyToken={bot.verify_token || ""} />
            )}

            <div className="pt-4 border-t space-y-6">
              <div className="flex items-center gap-2">
                <ShieldCheck className="text-leaf" size={18} />
                <h2 className="text-base font-semibold text-ink">Security and sender sign-in</h2>
              </div>

              <div>
                <label htmlFor="app_secret" className="block text-sm font-medium text-ink-soft mb-2">
                  Meta App Secret
                </label>
                <input
                  type="password"
                  id="app_secret"
                  value={appSecret}
                  onChange={(e) => setAppSecret(e.target.value)}
                  className="w-full px-4 py-2 border border-taupe rounded-lg focus:ring-2 focus:ring-azure focus:border-transparent"
                  placeholder={bot.signature_check ? "Saved. Leave empty to keep it" : "From your Meta app's Basic settings"}
                />
                <p className="mt-1 text-sm text-ink-mute">
                  {bot.signature_check
                    ? "Webhook calls are checked against Meta's signature."
                    : "Not set: webhook calls are not signature-checked. Set it so only Meta can send messages to this bot. Required for sender sign-in."}
                </p>
              </div>

              <div>
                <label htmlFor="identity_widget_id" className="block text-sm font-medium text-ink-soft mb-2">
                  Identity widget
                </label>
                <select
                  id="identity_widget_id"
                  value={identityWidgetId}
                  onChange={(e) => setIdentityWidgetId(e.target.value)}
                  className="w-full px-4 py-2 border border-taupe rounded-lg focus:ring-2 focus:ring-azure focus:border-transparent bg-white"
                >
                  <option value="">None: senders are not signed in</option>
                  {widgets.map((w) => (
                    <option key={w.widget_id} value={w.widget_id}>
                      {w.widget_name}
                    </option>
                  ))}
                </select>
                <p className="mt-1 text-sm text-ink-mute">
                  The chat widget your app uses. Its identity secret verifies who each WhatsApp sender is, the same
                  way it verifies users signed in to your app, and the agent&apos;s tools then act as that user.
                </p>
              </div>

              <div>
                <label htmlFor="identity_token_url" className="block text-sm font-medium text-ink-soft mb-2">
                  Identity endpoint
                </label>
                <input
                  type="url"
                  id="identity_token_url"
                  value={identityTokenUrl}
                  onChange={(e) => setIdentityTokenUrl(e.target.value)}
                  className="w-full px-4 py-2 border border-taupe rounded-lg focus:ring-2 focus:ring-azure focus:border-transparent"
                  placeholder="https://api.example.com/whatsapp/identity"
                />
                <p className="mt-1 text-sm text-ink-mute">
                  Your server&apos;s endpoint that returns a sender&apos;s identity token for their WhatsApp number.
                  Moving it to another address clears the saved header value, so enter it again.
                </p>
              </div>

              <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                <div>
                  <label htmlFor="identity_header_name" className="block text-sm font-medium text-ink-soft mb-2">
                    Header
                  </label>
                  <input
                    type="text"
                    id="identity_header_name"
                    value={identityHeaderName}
                    onChange={(e) => setIdentityHeaderName(e.target.value)}
                    className="w-full px-4 py-2 border border-taupe rounded-lg focus:ring-2 focus:ring-azure focus:border-transparent"
                  />
                </div>
                <div className="md:col-span-2">
                  <label htmlFor="identity_header_value" className="block text-sm font-medium text-ink-soft mb-2">
                    Header value
                  </label>
                  <input
                    type="password"
                    id="identity_header_value"
                    value={identityHeaderValue}
                    onChange={(e) => setIdentityHeaderValue(e.target.value)}
                    className="w-full px-4 py-2 border border-taupe rounded-lg focus:ring-2 focus:ring-azure focus:border-transparent"
                    placeholder={bot.has_identity_token_headers ? "Saved. Leave empty to keep it" : "e.g. your API key"}
                  />
                </div>
              </div>
            </div>

            <div className="flex justify-end gap-3 pt-4 border-t">
              <button
                type="button"
                onClick={() => router.push(`/agents/${agentName}/messaging-bots`)}
                className="px-6 py-2 border border-taupe rounded-lg text-ink-soft hover:bg-cream transition-colors"
                disabled={submitting}
              >
                Cancel
              </button>
              <button
                type="submit"
                disabled={submitting}
                className="px-6 py-2 bg-ink text-paper rounded-lg hover:bg-bark transition-colors disabled:opacity-50 disabled:cursor-not-allowed flex items-center gap-2"
              >
                {submitting ? (
                  <>
                    <div className="motion-safe:animate-spin rounded-full h-4 w-4 border-b-2 border-white" />
                    Updating…
                  </>
                ) : (
                  "Update WhatsApp Bot"
                )}
              </button>
            </div>
          </form>
        )}
      </div>
    </div>
  );
}
