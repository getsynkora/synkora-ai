/**
 * Synkora Agent Widget
 * Embeddable AI chat widget using Shadow DOM for full CSS isolation.
 * Usage: SynkoraWidget.init({ widgetId, apiKey, containerId, apiUrl, locale })
 * `locale` (e.g. "de") sets the language; it defaults to <html lang>, then the browser.
 */
(function (global) {
  "use strict";

  if (global.SynkoraWidget) return;

  // Patch pushState/replaceState once so SPA navigations (which don't trigger a real
  // page load, and therefore no popstate) still emit a detectable event. Used by the
  // page-context-awareness feature to reset stale host-supplied context on navigation.
  (function () {
    ["pushState", "replaceState"].forEach(function (method) {
      var original = history[method];
      history[method] = function () {
        var result = original.apply(this, arguments);
        global.dispatchEvent(new Event("synkoralocationchange"));
        return result;
      };
    });
  }());

  // Capture script origin at load time (document.currentScript is only available synchronously)
  var _scriptOrigin = (function () {
    try {
      var s = document.currentScript || (function () {
        var scripts = document.getElementsByTagName("script");
        return scripts[scripts.length - 1];
      }());
      return s && s.src ? new URL(s.src).origin : "";
    } catch (e) { return ""; }
  }());

  // ─── Helpers ─────────────────────────────────────────────────────────────────

  function uid() {
    return Math.random().toString(36).slice(2) + Date.now().toString(36);
  }

  function esc(t) {
    return String(t || "")
      .replace(/&/g, "&amp;").replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  // Only http(s) URLs may be used as link targets for tenant-configured URLs.
  function safeHttpUrl(u) {
    return /^https?:\/\//i.test(String(u || "").trim()) ? String(u).trim() : "";
  }

  // Image origins loaded automatically in chat: the widget's own origin and the Synkora API.
  // Any other host is click-to-load so prompt-injected images can't exfiltrate chat data.
  var _trustedImgOrigins = {};
  if (_scriptOrigin) _trustedImgOrigins[_scriptOrigin] = true;
  var _showImageLabel = "Show image";

  function isTrustedImg(src) {
    src = String(src || "");
    if (/^data:image\//i.test(src)) return true;
    // Browsers read "/\\evil.com" and "/<TAB>/evil.com" as protocol-relative, so never trust a
    // leading slash: reject backslashes/control characters and compare the resolved origin.
    if (/[\\\u0000-\u001f\u007f]/.test(src)) return false;
    try {
      var u = new URL(src, location.href);
      if (u.protocol !== "https:" && u.protocol !== "http:") return false;
      return u.origin === location.origin || !!_trustedImgOrigins[u.origin]; // host page or trusted
    } catch (e) { return false; }
  }

  // ─── Languages ───────────────────────────────────────────────────────────────
  // English, German and French are built in. Pass `locale` to init() (e.g. "de",
  // "fr-CA"), or leave it out to follow <html lang> and then the browser language. To
  // add a language or reword some text, pass `strings`; anything missing is English:
  //   SynkoraWidget.init({ ..., locale: "es", strings: { es: { send: "Enviar" } } })
  // In French a no-break space (\u00a0) comes before ? ! and : so they never start a line.

  var STRINGS = {
    en: {
      "open_chat": "Open chat",
      "close_chat": "Close chat",
      "close": "Close",
      "back": "Back",
      "more_options": "More options",
      "dismiss": "Dismiss",
      "clear_page_context": "Clear page context",
      "page_context": "Page context",
      "default_agent_name": "AI Assistant",
      "message_placeholder": "Message…",
      "message_label": "Message",
      "attach_file": "Attach file",
      "voice_input": "Voice input",
      "stop_recording": "Stop recording",
      "send": "Send",
      "greeting": "Hi there 👋",
      "greeting_sub": "How can we help?",
      "ai_title": "Ask AI",
      "ai_greeting": "How can I help?",
      "ai_greeting_named": "Hi {name}, how can I help?",
      "ai_subtitle": "Ask how to do something and I will walk you through it.",
      "ai_widen": "Widen panel",
      "ai_cancel": "Cancel",
      "ai_confirmed": "Confirmed",
      "ai_cancelled": "Cancelled",
      "ai_step_done": "Done",
      "ai_step_failed": "Failed",
      "ai_narrow": "Narrow panel",
      "ai_topics": "Topics",
      "ai_more_topics": "More topics",
      "ai_show_as_chip": "Show as chip",
      "ai_pin_topic": "Show {label} as a chip",
      "ai_guides": "{n} guides",
      "ai_guide": "1 guide",
      "ai_context": "Context:",
      "ai_remove_context": "Ask without this page",
      "ai_add_context": "Add context: {label}",
      "ai_ask_about": "Ask about {title}…",
      "ai_rows": "{n} rows",
      "ai_row": "1 row",
      "ai_message": "Message",
      "ai_draft_hint": "Change the text here before you send it.",
      "ai_draft_sent": "Sent as written above.",
      "ai_step_running": "In progress",
      "ai_working": "Working: step {n} of {total}",
      "ai_today": "Today",
      "ai_earlier": "Earlier",
      "ai_no_chats": "No chats yet. Ask something and it will be kept here.",
      "ai_delete_chat": "Delete chat: {title}",
      "ai_close_chats": "Close recent chats",
      "usage_used": "{percent}% used",
      "usage_title": "Your AI usage limit",
      "usage_upgrade": "Upgrade",
      "usage_remaining": "About {remaining} of {limit} questions remaining",
      "usage_renews": "Renews",
      "usage_out_title": "You are out of credit. Please upgrade.",
      "usage_out_text": "You cannot send any more messages to the AI agent until you upgrade.",
      "send_us_a_message": "Send us a message",
      "powered_by_ai": "Powered by AI",
      "powered_by_prefix": "Powered by ",
      "status_online": "Online",
      "new_chat": "New chat",
      "recent_chats": "Recent chats",
      "expand_window": "Expand window",
      "collapse_window": "Collapse window",
      "download_transcript": "Download transcript",
      "end_chat": "End chat",
      "copy": "Copy",
      "copied": "Copied!",
      "show_image": "Show image",
      "failed": "Failed",
      "transcript_title": "Conversation with {agent}",
      "you": "You",
      "support": "Support",
      "recent_conversations": "Recent conversations",
      "view_all": "View all",
      "no_previous_conversations": "No previous conversations yet.",
      "just_now": "Just now",
      "steps": "{n} steps",
      "minutes_ago": "{n}m ago",
      "hours_ago": "{n}h ago",
      "days_ago": "{n}d ago",
      "conversation": "Conversation",
      "privacy_text_default": "By chatting, you agree to our",
      "privacy_policy": "Privacy Policy",
      "suggestions": "Suggestions",
      "chat_ended": "Chat ended",
      "conversation_ended": "This conversation has ended",
      "history_saved": "Your chat history is saved above.",
      "start_new_conversation": "Start new conversation",
      "remove": "Remove",
      "mic_blocked_mac": "Allow mic: System Settings → Privacy → Microphone → enable your browser",
      "mic_blocked": "Microphone blocked — check browser or OS permissions",
      "voice_note": "Voice note · {time}",
      "investigating": "Investigating...",
      "using_tool": "Using {tool}…",
      "probe_time": "Need help with anything? I'm here to assist.",
      "probe_scroll": "Looks like you've been exploring — can I answer any questions?",
      "probe_form": "Stuck on the form? I can help you fill it out.",
      "pioneer_title": "You sparked an investigation!",
      "pioneer_body_one": "Your last question was complex enough that the AI used {n} tool to answer it. It may already be helping others.",
      "pioneer_body_many": "Your last question was complex enough that the AI used {n} tools to answer it. It may already be helping others.",
      "error_generic": "Sorry, something went wrong. Please try again.",
      "error_default": "An error occurred.",
      "notification_replied": "{agent} replied",
      "answer_ready": "Your answer is ready.",
      "approval_required": "Approval required: ",
      "approve": "Approve",
      "reject": "Reject",
      "approved": "✓ Approved — action will proceed.",
      "rejected": "✗ Rejected.",
      "request_failed": "Request failed.",
      "handoff_connected": "Connected to support. A human agent will respond shortly.",
      "handoff_ended": "Support session ended. You are now chatting with the AI assistant again.",
      "chart_show_table": "Show as table",
      "chart_show_chart": "Show as chart",
      "chart_show_all": "Show all {n} rows",
      "chart_show_fewer": "Show fewer rows"
    },
    de: {
      "open_chat": "Chat öffnen",
      "close_chat": "Chat schließen",
      "close": "Schließen",
      "back": "Zurück",
      "more_options": "Weitere Optionen",
      "dismiss": "Ausblenden",
      "clear_page_context": "Seitenkontext entfernen",
      "page_context": "Seitenkontext",
      "default_agent_name": "KI-Assistent",
      "message_placeholder": "Nachricht …",
      "message_label": "Nachricht",
      "attach_file": "Datei anhängen",
      "voice_input": "Spracheingabe",
      "stop_recording": "Aufnahme beenden",
      "send": "Senden",
      "greeting": "Hallo 👋",
      "greeting_sub": "Wie können wir helfen?",
      "ai_title": "KI fragen",
      "ai_greeting": "Wie kann ich helfen?",
      "ai_greeting_named": "Hallo {name}, wie kann ich helfen?",
      "ai_subtitle": "Fragen Sie, wie etwas geht, und ich führe Sie Schritt für Schritt hindurch.",
      "ai_widen": "Bereich verbreitern",
      "ai_cancel": "Abbrechen",
      "ai_confirmed": "Bestätigt",
      "ai_cancelled": "Abgebrochen",
      "ai_step_done": "Erledigt",
      "ai_step_failed": "Fehlgeschlagen",
      "ai_narrow": "Bereich verkleinern",
      "ai_topics": "Themen",
      "ai_more_topics": "Weitere Themen",
      "ai_show_as_chip": "Als Chip zeigen",
      "ai_pin_topic": "{label} als Chip zeigen",
      "ai_guides": "{n} Anleitungen",
      "ai_guide": "1 Anleitung",
      "ai_context": "Kontext:",
      "ai_remove_context": "Ohne diese Seite fragen",
      "ai_add_context": "Kontext hinzufügen: {label}",
      "ai_ask_about": "Frage zu {title} …",
      "ai_rows": "{n} Zeilen",
      "ai_row": "1 Zeile",
      "ai_message": "Nachricht",
      "ai_draft_hint": "Ändern Sie den Text hier, bevor Sie ihn senden.",
      "ai_draft_sent": "So gesendet, wie oben geschrieben.",
      "ai_step_running": "In Arbeit",
      "ai_working": "In Arbeit: Schritt {n} von {total}",
      "ai_today": "Heute",
      "ai_earlier": "Früher",
      "ai_no_chats": "Noch keine Chats. Stellen Sie eine Frage, sie wird hier gespeichert.",
      "ai_delete_chat": "Chat löschen: {title}",
      "ai_close_chats": "Letzte Chats schließen",
      "usage_used": "{percent} % genutzt",
      "usage_title": "Ihr KI-Nutzungslimit",
      "usage_upgrade": "Upgrade",
      "usage_remaining": "Noch etwa {remaining} von {limit} Fragen übrig",
      "usage_renews": "Erneuert sich",
      "usage_out_title": "Ihr Guthaben ist aufgebraucht. Bitte führen Sie ein Upgrade durch.",
      "usage_out_text": "Sie können dem KI-Agenten erst nach einem Upgrade wieder Nachrichten senden.",
      "send_us_a_message": "Schreiben Sie uns",
      "powered_by_ai": "Bereitgestellt von KI",
      "powered_by_prefix": "Bereitgestellt von ",
      "status_online": "Online",
      "new_chat": "Neuer Chat",
      "recent_chats": "Letzte Chats",
      "expand_window": "Fenster vergrößern",
      "collapse_window": "Fenster verkleinern",
      "download_transcript": "Verlauf herunterladen",
      "end_chat": "Chat beenden",
      "copy": "Kopieren",
      "copied": "Kopiert!",
      "show_image": "Bild anzeigen",
      "failed": "Fehlgeschlagen",
      "transcript_title": "Unterhaltung mit {agent}",
      "you": "Sie",
      "support": "Support",
      "recent_conversations": "Letzte Unterhaltungen",
      "view_all": "Alle anzeigen",
      "no_previous_conversations": "Noch keine Unterhaltungen.",
      "just_now": "Gerade eben",
      "steps": "{n} Schritte",
      "minutes_ago": "vor {n} Min.",
      "hours_ago": "vor {n} Std.",
      "days_ago": "vor {n} T.",
      "conversation": "Unterhaltung",
      "privacy_text_default": "Durch die Nutzung des Chats akzeptieren Sie unsere",
      "privacy_policy": "Datenschutzerklärung",
      "suggestions": "Vorschläge",
      "chat_ended": "Chat beendet",
      "conversation_ended": "Diese Unterhaltung ist beendet",
      "history_saved": "Ihr Chatverlauf ist oben gespeichert.",
      "start_new_conversation": "Neue Unterhaltung starten",
      "remove": "Entfernen",
      "mic_blocked_mac": "Mikrofon erlauben: Systemeinstellungen → Datenschutz → Mikrofon → Ihren Browser aktivieren",
      "mic_blocked": "Mikrofon blockiert — prüfen Sie die Berechtigungen von Browser oder Betriebssystem",
      "voice_note": "Sprachnachricht · {time}",
      "investigating": "Wird untersucht...",
      "using_tool": "Verwende {tool}…",
      "probe_time": "Brauchen Sie bei etwas Hilfe? Ich bin für Sie da.",
      "probe_scroll": "Sie schauen sich gerade um — kann ich Fragen beantworten?",
      "probe_form": "Hängen Sie beim Formular fest? Ich helfe Ihnen gern beim Ausfüllen.",
      "pioneer_title": "Sie haben eine Untersuchung angestoßen!",
      "pioneer_body_one": "Ihre letzte Frage war so komplex, dass die KI {n} Tool zur Beantwortung genutzt hat. Vielleicht hilft das bereits anderen.",
      "pioneer_body_many": "Ihre letzte Frage war so komplex, dass die KI {n} Tools zur Beantwortung genutzt hat. Vielleicht hilft das bereits anderen.",
      "error_generic": "Entschuldigung, etwas ist schiefgelaufen. Bitte versuchen Sie es erneut.",
      "error_default": "Ein Fehler ist aufgetreten.",
      "notification_replied": "{agent} hat geantwortet",
      "answer_ready": "Ihre Antwort ist fertig.",
      "approval_required": "Freigabe erforderlich: ",
      "approve": "Freigeben",
      "reject": "Ablehnen",
      "approved": "✓ Freigegeben — die Aktion wird ausgeführt.",
      "rejected": "✗ Abgelehnt.",
      "request_failed": "Anfrage fehlgeschlagen.",
      "handoff_connected": "Mit dem Support verbunden. Ein Mitarbeiter antwortet in Kürze.",
      "handoff_ended": "Support-Sitzung beendet. Sie chatten jetzt wieder mit dem KI-Assistenten.",
      "chart_show_table": "Als Tabelle anzeigen",
      "chart_show_chart": "Als Diagramm anzeigen",
      "chart_show_all": "Alle {n} Zeilen anzeigen",
      "chart_show_fewer": "Weniger Zeilen anzeigen"
    },
    fr: {
      "open_chat": "Ouvrir la discussion",
      "close_chat": "Fermer la discussion",
      "close": "Fermer",
      "back": "Retour",
      "more_options": "Plus d'options",
      "dismiss": "Ignorer",
      "clear_page_context": "Retirer le contexte de la page",
      "page_context": "Contexte de la page",
      "default_agent_name": "Assistant IA",
      "message_placeholder": "Message…",
      "message_label": "Message",
      "attach_file": "Joindre un fichier",
      "voice_input": "Saisie vocale",
      "stop_recording": "Arrêter l'enregistrement",
      "send": "Envoyer",
      "greeting": "Bonjour 👋",
      "greeting_sub": "Comment pouvons-nous vous aider\u00a0?",
      "ai_title": "Demander à l'IA",
      "ai_greeting": "Comment puis-je vous aider\u00a0?",
      "ai_greeting_named": "Bonjour {name}, comment puis-je vous aider\u00a0?",
      "ai_subtitle": "Demandez comment faire quelque chose et je vous guiderai pas à pas.",
      "ai_widen": "Élargir le panneau",
      "ai_cancel": "Annuler",
      "ai_confirmed": "Confirmé",
      "ai_cancelled": "Annulé",
      "ai_step_done": "Terminé",
      "ai_step_failed": "Échec",
      "ai_narrow": "Réduire le panneau",
      "ai_topics": "Sujets",
      "ai_more_topics": "Plus de sujets",
      "ai_show_as_chip": "Afficher en pastille",
      "ai_pin_topic": "Afficher {label} en pastille",
      "ai_guides": "{n} guides",
      "ai_guide": "1 guide",
      "ai_context": "Contexte\u00a0:",
      "ai_remove_context": "Demander sans cette page",
      "ai_add_context": "Ajouter le contexte\u00a0: {label}",
      "ai_ask_about": "Question sur {title}…",
      "ai_rows": "{n} lignes",
      "ai_row": "1 ligne",
      "ai_message": "Message",
      "ai_draft_hint": "Modifiez le texte ici avant de l'envoyer.",
      "ai_draft_sent": "Envoyé tel qu'écrit ci-dessus.",
      "ai_step_running": "En cours",
      "ai_working": "En cours\u00a0: étape {n} sur {total}",
      "ai_today": "Aujourd'hui",
      "ai_earlier": "Plus tôt",
      "ai_no_chats": "Aucune discussion pour l'instant. Posez une question et elle sera conservée ici.",
      "ai_delete_chat": "Supprimer la discussion\u00a0: {title}",
      "ai_close_chats": "Fermer les discussions récentes",
      "usage_used": "{percent} % utilisés",
      "usage_title": "Votre limite d'utilisation de l'IA",
      "usage_upgrade": "Mettre à niveau",
      "usage_remaining": "Environ {remaining} questions restantes sur {limit}",
      "usage_renews": "Renouvellement",
      "usage_out_title": "Votre crédit est épuisé. Veuillez mettre à niveau.",
      "usage_out_text": "Vous ne pouvez plus envoyer de messages à l'agent IA tant que vous n'avez pas mis à niveau.",
      "send_us_a_message": "Envoyez-nous un message",
      "powered_by_ai": "Propulsé par l'IA",
      "powered_by_prefix": "Propulsé par ",
      "status_online": "En ligne",
      "new_chat": "Nouvelle discussion",
      "recent_chats": "Discussions récentes",
      "expand_window": "Agrandir la fenêtre",
      "collapse_window": "Réduire la fenêtre",
      "download_transcript": "Télécharger la transcription",
      "end_chat": "Terminer la discussion",
      "copy": "Copier",
      "copied": "Copié\u00a0!",
      "show_image": "Afficher l'image",
      "failed": "Échec",
      "transcript_title": "Conversation avec {agent}",
      "you": "Vous",
      "support": "Assistance",
      "recent_conversations": "Conversations récentes",
      "view_all": "Tout afficher",
      "no_previous_conversations": "Aucune conversation pour l'instant.",
      "just_now": "À l'instant",
      "steps": "{n} étapes",
      "minutes_ago": "il y a {n} min",
      "hours_ago": "il y a {n} h",
      "days_ago": "il y a {n} j",
      "conversation": "Conversation",
      "privacy_text_default": "En poursuivant cette discussion, vous acceptez notre",
      "privacy_policy": "Politique de confidentialité",
      "suggestions": "Suggestions",
      "chat_ended": "Discussion terminée",
      "conversation_ended": "Cette conversation est terminée",
      "history_saved": "L'historique de votre discussion est conservé ci-dessus.",
      "start_new_conversation": "Démarrer une nouvelle conversation",
      "remove": "Retirer",
      "mic_blocked_mac": "Autoriser le micro\u00a0: Réglages Système → Confidentialité → Microphone → activez votre navigateur",
      "mic_blocked": "Microphone bloqué — vérifiez les autorisations du navigateur ou du système",
      "voice_note": "Note vocale · {time}",
      "investigating": "Analyse en cours...",
      "using_tool": "Utilisation de {tool}…",
      "probe_time": "Besoin d'aide\u00a0? Je suis là pour vous aider.",
      "probe_scroll": "Vous explorez la page — puis-je répondre à vos questions\u00a0?",
      "probe_form": "Bloqué sur le formulaire\u00a0? Je peux vous aider à le remplir.",
      "pioneer_title": "Vous avez lancé une investigation\u00a0!",
      "pioneer_body_one": "Votre dernière question était assez complexe pour que l'IA utilise {n} outil pour y répondre. Cela aide peut-être déjà d'autres personnes.",
      "pioneer_body_many": "Votre dernière question était assez complexe pour que l'IA utilise {n} outils pour y répondre. Cela aide peut-être déjà d'autres personnes.",
      "error_generic": "Désolé, une erreur s'est produite. Veuillez réessayer.",
      "error_default": "Une erreur s'est produite.",
      "notification_replied": "{agent} a répondu",
      "answer_ready": "Votre réponse est prête.",
      "approval_required": "Approbation requise\u00a0: ",
      "approve": "Approuver",
      "reject": "Refuser",
      "approved": "✓ Approuvé — l'action va se poursuivre.",
      "rejected": "✗ Refusé.",
      "request_failed": "La requête a échoué.",
      "handoff_connected": "Connecté à l'assistance. Un conseiller vous répondra sous peu.",
      "handoff_ended": "Session d'assistance terminée. Vous discutez de nouveau avec l'assistant IA.",
      "chart_show_table": "Afficher en tableau",
      "chart_show_chart": "Afficher en graphique",
      "chart_show_all": "Afficher les {n} lignes",
      "chart_show_fewer": "Afficher moins de lignes"
    }
  };

  // "DE" -> "de", "pt_BR" -> "pt-BR"; "" when it is not a language code.
  function normalizeLocale(v) {
    if (typeof v !== "string") return "";
    var code = v.trim().replace(/_/g, "-");
    if (!/^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8}){0,3}$/.test(code) || code.length > 20) return "";
    var parts = code.split("-");
    parts[0] = parts[0].toLowerCase();
    return parts.join("-");
  }

  function pickLocale(requested) {
    return normalizeLocale(requested) ||
      normalizeLocale(document.documentElement && document.documentElement.lang) ||
      normalizeLocale(navigator.language) ||
      "en";
  }

  // Strings for one language: English, then the built-in language, then the host's own.
  function buildStrings(tag, custom) {
    var lang = tag.split("-")[0];
    var merged = {};
    [STRINGS.en, STRINGS[lang], custom && custom[tag], custom && custom[lang]].forEach(function (table) {
      if (!table) return;
      Object.keys(table).forEach(function (k) {
        if (typeof table[k] === "string") merged[k] = table[k];
      });
    });
    return merged;
  }

  // The chat stream goes through the browser's own fetch, from a blank frame of this page. Host pages often
  // wrap window.fetch (session recorders such as LogRocket read a copy of each whole response first), which
  // holds a stream back until it ends: no steps, then the full answer at once.
  var nativeFetch = null;
  function streamFetch(url, init) {
    if (!nativeFetch) {
      try {
        var frame = document.createElement("iframe");
        frame.setAttribute("aria-hidden", "true");
        frame.tabIndex = -1;
        frame.style.display = "none";
        (document.body || document.documentElement).appendChild(frame);
        var w = frame.contentWindow;
        if (w && typeof w.fetch === "function") nativeFetch = w.fetch.bind(w);
      } catch (_) {}
      if (!nativeFetch) nativeFetch = window.fetch.bind(window);
    }
    return nativeFetch(url, init);
  }

  function fmt(text, vars) {
    return String(text).replace(/\{(\w+)\}/g, function (m, name) {
      return vars && vars[name] !== undefined ? String(vars[name]) : m;
    });
  }

  function hexToRgb(hex) {
    hex = (hex || "").replace(/^#/, "");
    if (hex.length === 3) hex = hex.split("").map(function (c) { return c + c; }).join("");
    if (hex.length !== 6) return "121,223,188";
    var n = parseInt(hex, 16);
    return [(n >> 16) & 255, (n >> 8) & 255, n & 255].join(",");
  }

  function darkenHex(hex, amount) {
    hex = (hex || "").replace(/^#/, "");
    if (hex.length === 3) hex = hex.split("").map(function (c) { return c + c; }).join("");
    if (hex.length !== 6) return "#2d8b69";
    var n = parseInt(hex, 16);
    var r = Math.max(0, ((n >> 16) & 255) - amount);
    var g = Math.max(0, ((n >> 8) & 255) - amount);
    var b = Math.max(0, (n & 255) - amount);
    return "#" + [r, g, b].map(function (v) { return v.toString(16).padStart(2, "0"); }).join("");
  }

  function luminance(hex) {
    hex = (hex || "").replace(/^#/, "");
    if (hex.length === 3) hex = hex.split("").map(function (c) { return c + c; }).join("");
    if (hex.length !== 6) return 0.5;
    var n = parseInt(hex, 16);
    var r = ((n >> 16) & 255) / 255;
    var g = ((n >> 8) & 255) / 255;
    var b = (n & 255) / 255;
    r = r < 0.04045 ? r / 12.92 : Math.pow((r + 0.055) / 1.055, 2.4);
    g = g < 0.04045 ? g / 12.92 : Math.pow((g + 0.055) / 1.055, 2.4);
    b = b < 0.04045 ? b / 12.92 : Math.pow((b + 0.055) / 1.055, 2.4);
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  }

  function timeNow(locale) {
    return new Date().toLocaleTimeString(locale || [], { hour: "2-digit", minute: "2-digit" });
  }

  // ─── Markdown Parser ─────────────────────────────────────────────────────────

  function inlineMd(raw) {
    if (!raw) return "";
    var ph = [];
    var s = raw;

    // Protect inline code first
    s = s.replace(/`([^`\n]+)`/g, function (_, c) {
      ph.push("<code>" + esc(c) + "</code>");
      return "\x00" + (ph.length - 1) + "\x00";
    });

    // Images
    s = s.replace(/!\[([^\]]*)\]\(([^)]+)\)/g, function (_, alt, src) {
      if (!/^(https?:\/\/|\/|data:image\/)/.test(src)) return esc(alt || "");
      if (isTrustedImg(src)) {
        ph.push('<img src="' + esc(src) + '" alt="' + esc(alt) + '" class="snkr-img" loading="lazy">');
      } else {
        var host = src;
        try { host = new URL(src).host; } catch (e) {}
        ph.push('<span class="snkr-img-gate">' + esc(host) + ' <button type="button" class="snkr-img-show" data-src="' +
          esc(src) + '" data-alt="' + esc(alt) + '">' + esc(_showImageLabel) + '</button></span>');
      }
      return "\x00" + (ph.length - 1) + "\x00";
    });

    // Links
    s = s.replace(/\[([^\]]+)\]\(([^)]+)\)/g, function (_, label, href) {
      if (href === "#ask") {
        ph.push('<a href="#ask" class="snkr-ask-link">' + esc(label) + '</a>');
        return "\x00" + (ph.length - 1) + "\x00";
      }
      if (!/^(https?:\/\/|mailto:|\/)/i.test(href)) return esc(label);
      ph.push('<a href="' + esc(href) + '" target="_blank" rel="noopener noreferrer">' + esc(label) + '</a>');
      return "\x00" + (ph.length - 1) + "\x00";
    });

    // Escape remaining text
    s = esc(s);

    // Bold
    s = s.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/__(.+?)__/g, "<strong>$1</strong>");
    // Italic
    s = s.replace(/\*([^*\n]+)\*/g, "<em>$1</em>");
    s = s.replace(/_([^_\n\s][^_\n]*)_/g, "<em>$1</em>");
    // Strikethrough
    s = s.replace(/~~(.+?)~~/g, "<del>$1</del>");

    // Restore placeholders
    s = s.replace(/\x00(\d+)\x00/g, function (_, i) { return ph[+i]; });
    return s;
  }

  function parseCells(line) {
    return line.split("|")
      .map(function (c) { return c.trim(); })
      .filter(function (c, i, a) {
        return !(i === 0 && c === "") && !(i === a.length - 1 && c === "");
      });
  }

  // A markdown table. A column is right-aligned when its separator says so (---:) or it holds only figures.
  // In a cell, text after <br> is a second, quieter line; a lone percentage gets a bar; a first-column cell
  // with a second line (a person and their email, say) gets their initials. The row count is filled in by
  // the assistant layout (data-rows).
  var TABLE_FIGURE = /^[-−+]?[$€£¥]?\s?\d[\d.,\s]*(%|[a-zA-Z€$]{0,3})?$/;
  function mdTable(headers, separators, rows) {
    var split = function (cell) {
      var parts = String(cell || "").split(/<br\s*\/?>/i);
      return { main: parts[0].trim(), sub: parts.slice(1).join(" ").trim() };
    };
    var cells = rows.map(function (r) { return r.map(split); });
    var right = headers.map(function (_, c) {
      if (/^\s*[^:]*-+:\s*$/.test(separators[c] || "")) return true;
      var filled = cells.filter(function (r) { return r[c] && r[c].main; });
      return filled.length > 0 && filled.every(function (r) { return TABLE_FIGURE.test(r[c].main.replace(/[*_`]/g, "")); });
    });
    var html = '<div class="snkr-table-wrap"><table><thead><tr>';
    headers.forEach(function (h, c) { html += "<th" + (right[c] ? ' class="snkr-tb-right"' : "") + ">" + inlineMd(h) + "</th>"; });
    html += "</tr></thead><tbody>";
    cells.forEach(function (r) {
      html += "<tr>";
      r.forEach(function (cell, c) {
        var plain = cell.main.replace(/[*_`]/g, "");
        var pct = /^(\d{1,3}(?:[.,]\d+)?)\s?%$/.exec(plain);
        var share = pct ? parseFloat(pct[1].replace(",", ".")) : NaN;
        var cls = [];
        if (right[c]) cls.push("snkr-tb-right");
        if (c === 0) cls.push("snkr-tb-first");
        if (/^[-−]\s?[$€£¥]?\d/.test(plain)) cls.push("snkr-tb-neg");
        var inner = inlineMd(cell.main) +
          (cell.sub ? '<span class="snkr-tb-sub">' + inlineMd(cell.sub) + "</span>" : "") +
          (share >= 0 && share <= 100 ? '<span class="snkr-tb-bar"><i style="width:' + share + '%"></i></span>' : "");
        if (c === 0 && cell.sub && plain) {
          var initials = plain.split(/\s+/).filter(Boolean).slice(0, 2).map(function (w) { return w.charAt(0); }).join("").toUpperCase();
          inner = '<span class="snkr-tb-person"><span class="snkr-tb-av" aria-hidden="true">' + esc(initials) + "</span><span>" + inner + "</span></span>";
        }
        html += "<td" + (cls.length ? ' class="' + cls.join(" ") + '"' : "") + ">" + inner + "</td>";
      });
      html += "</tr>";
    });
    return html + '</tbody></table><div class="snkr-tb-foot" data-rows="' + rows.length + '"></div></div>';
  }

  function mdParse(text, streaming, copyLabel) {
    if (!text) return "";

    // Close unclosed code fence during streaming for clean partial render
    var fences = (text.match(/^```/gm) || []).length;
    if (streaming && fences % 2 !== 0) text += "\n```";

    var lines = text.split("\n");
    var out = "";
    var i = 0;

    while (i < lines.length) {
      var line = lines[i];

      // ── Fenced code block ──────────────────────────────────────────
      var fm = line.match(/^```([\w+#.-]*)[^`]*$/); // language, then an optional title
      if (fm) {
        var lang = fm[1];
        var codeLines = [];
        i++;
        while (i < lines.length && !lines[i].match(/^```\s*$/)) {
          codeLines.push(lines[i]);
          i++;
        }
        i++; // skip closing ```
        out += '<div class="snkr-pre">' +
          '<div class="snkr-code-hdr">' +
            '<span class="snkr-lang-tag">' + (lang ? esc(lang) : "") + '</span>' +
            '<button class="snkr-copy-btn">' + esc(copyLabel || "Copy") + '</button>' +
          '</div>' +
          '<pre><code>' + esc(codeLines.join("\n")) + '</code></pre>' +
          '</div>';
        continue;
      }

      // ── Table ──────────────────────────────────────────────────────
      if (line.includes("|") && i + 1 < lines.length && /^\|?[\s:\-|]+\|/.test(lines[i + 1])) {
        out += mdTable(parseCells(line), parseCells(lines[i + 1]), (function () {
          var rows = [];
          i += 2; // skip header + separator
          while (i < lines.length && lines[i].includes("|")) { rows.push(parseCells(lines[i])); i++; }
          return rows;
        }()));
        continue;
      }

      // ── Heading ────────────────────────────────────────────────────
      var hm = line.match(/^(#{1,6})\s+(.+)$/);
      if (hm) {
        var lvl = hm[1].length;
        out += "<h" + lvl + ">" + inlineMd(hm[2]) + "</h" + lvl + ">";
        i++;
        continue;
      }

      // ── Blockquote ─────────────────────────────────────────────────
      if (/^>\s?/.test(line)) {
        var bqLines = [];
        while (i < lines.length && /^>\s?/.test(lines[i])) {
          bqLines.push(lines[i].replace(/^>\s?/, ""));
          i++;
        }
        out += "<blockquote>" + bqLines.map(inlineMd).join("<br>") + "</blockquote>";
        continue;
      }

      // ── Unordered list ─────────────────────────────────────────────
      if (/^[-*+]\s+/.test(line)) {
        out += "<ul>";
        while (i < lines.length && /^[-*+]\s+/.test(lines[i])) {
          out += "<li>" + inlineMd(lines[i].replace(/^[-*+]\s+/, "")) + "</li>";
          i++;
        }
        out += "</ul>";
        continue;
      }

      // ── Ordered list ───────────────────────────────────────────────
      if (/^\d+\.\s+/.test(line)) {
        out += "<ol>";
        while (i < lines.length && /^\d+\.\s+/.test(lines[i])) {
          out += "<li>" + inlineMd(lines[i].replace(/^\d+\.\s+/, "")) + "</li>";
          i++;
        }
        out += "</ol>";
        continue;
      }

      // ── Horizontal rule ────────────────────────────────────────────
      if (/^[-*_]{3,}\s*$/.test(line.trim())) {
        out += "<hr>";
        i++;
        continue;
      }

      // ── Blank line ─────────────────────────────────────────────────
      if (line.trim() === "") { i++; continue; }

      // ── Paragraph ──────────────────────────────────────────────────
      // The current line always belongs to this paragraph: it matched no block rule above (for example a table
      // header whose separator row has not streamed in yet, or a "|" in a sentence). Stopping before it would never
      // advance i, and the loop would spin forever and freeze the page.
      var pLines = [lines[i]];
      i++;
      while (
        i < lines.length &&
        lines[i].trim() !== "" &&
        !lines[i].match(/^#{1,6}\s/) &&
        !lines[i].match(/^[-*+]\s+/) &&
        !lines[i].match(/^\d+\.\s+/) &&
        !lines[i].match(/^>\s?/) &&
        !lines[i].match(/^```/) &&
        !/^[-*_]{3,}\s*$/.test(lines[i].trim()) &&
        !lines[i].includes("|")
      ) {
        pLines.push(lines[i]);
        i++;
      }
      out += "<p>" + pLines.map(inlineMd).join("<br>") + "</p>";
    }

    return out;
  }

  // ─── Shadow DOM CSS ───────────────────────────────────────────────────────────

  var CSS = `
    @font-face { font-family: 'Inter'; font-style: normal; font-weight: 400; font-display: swap; src: url('__FONT_ORIGIN__/fonts/inter-400.woff2') format('woff2'); unicode-range: U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+2074,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD; }
    @font-face { font-family: 'Inter'; font-style: normal; font-weight: 500; font-display: swap; src: url('__FONT_ORIGIN__/fonts/inter-500.woff2') format('woff2'); unicode-range: U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+2074,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD; }
    @font-face { font-family: 'Inter'; font-style: normal; font-weight: 600; font-display: swap; src: url('__FONT_ORIGIN__/fonts/inter-600.woff2') format('woff2'); unicode-range: U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+2074,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD; }
    @font-face { font-family: 'Inter'; font-style: normal; font-weight: 700; font-display: swap; src: url('__FONT_ORIGIN__/fonts/inter-700.woff2') format('woff2'); unicode-range: U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+2074,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD; }

    *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
    :host { all: initial; }

    /* ── Toggle FAB ──────────────────── */
    #snkr-toggle {
      position: fixed; bottom: 28px; right: 28px; z-index: 2147483647;
      width: 60px; height: 60px; border-radius: 50%; border: none;
      background: linear-gradient(135deg, var(--snkr-c, #79dfbc) 0%, var(--snkr-cd, #2d8b69) 100%);
      color: #171717;
      box-shadow: 0 8px 28px rgba(var(--snkr-rgb, 121,223,188), 0.34), 0 8px 18px rgba(23,23,23,0.18);
      cursor: pointer; display: flex; align-items: center; justify-content: center;
      padding: 0; outline: none;
      transition: transform 0.2s cubic-bezier(0.34,1.56,0.64,1), box-shadow 0.2s ease;
    }
    #snkr-toggle:hover {
      transform: scale(1.1);
      box-shadow: 0 12px 34px rgba(var(--snkr-rgb, 121,223,188), 0.38), 0 6px 16px rgba(23,23,23,0.22);
    }
    #snkr-toggle:active { transform: scale(0.96); }
    #snkr-toggle svg { pointer-events: none; }
    #snkr-toggle::before {
      content: ''; position: absolute; inset: -4px; border-radius: 50%;
      border: 2px solid rgba(var(--snkr-rgb, 121,223,188), 0.34);
      animation: snkr-pulse 2.4s ease-out infinite;
    }
    @keyframes snkr-pulse {
      0%   { transform: scale(1);    opacity: 0.7; }
      70%  { transform: scale(1.35); opacity: 0; }
      100% { transform: scale(1.35); opacity: 0; }
    }

    /* ── Panel ───────────────────────── */
    #snkr-panel {
      position: fixed; bottom: 104px; right: 28px; z-index: 2147483646;
      width: 420px; height: 660px; background: #F8FAFC; border-radius: 24px;
      overflow: hidden; display: none; flex-direction: column;
      font-family: 'Avenir Next', 'Inter', system-ui, -apple-system, sans-serif;
      font-size: 14px; line-height: 1.5; color: #0F172A;
      border: 1px solid rgba(0,0,0,0.08);
      box-shadow: 0 30px 80px rgba(0,0,0,0.14), 0 10px 24px rgba(0,0,0,0.07);
      transform-origin: bottom right;
      transition: width 0.25s ease, height 0.25s ease;
    }
    #snkr-panel.open {
      display: flex;
      animation: snkr-slidein 0.26s cubic-bezier(0.34,1.4,0.64,1) both;
    }
    #snkr-panel.snkr-expanded { width: 600px; height: 820px; }
    @keyframes snkr-slidein {
      from { opacity: 0; transform: scale(0.88) translateY(16px); }
      to   { opacity: 1; transform: scale(1)    translateY(0); }
    }

    /* ── Home Screen ─────────────────── */
    #snkr-home { display: flex; flex-direction: column; flex: 1; min-height: 0; }
    #snkr-home-hero {
      background: radial-gradient(circle at top right, rgba(var(--snkr-rgb, 121,223,188), 0.18), transparent 28%), linear-gradient(160deg, #171717 0%, #23221f 100%);
      padding: 22px 20px 24px; position: relative; flex-shrink: 0;
    }
    #snkr-home-top { display: flex; align-items: flex-start; justify-content: space-between; margin-bottom: 16px; }
    #snkr-home-avatar {
      width: 48px; height: 48px; border-radius: 50%;
      background: rgba(var(--snkr-rgb, 121,223,188), 0.16); border: 2px solid rgba(255,255,255,0.16);
      display: flex; align-items: center; justify-content: center;
      font-size: 20px; font-weight: 700; color: #fff; overflow: hidden; flex-shrink: 0;
    }
    #snkr-home-avatar img { width: 100%; height: 100%; object-fit: cover; border-radius: 50%; }
    #snkr-home-close {
      background: rgba(255,255,255,0.08); border: none; cursor: pointer; color: #fff;
      width: 30px; height: 30px; border-radius: 50%;
      display: flex; align-items: center; justify-content: center;
      padding: 0; outline: none; transition: background 0.15s; flex-shrink: 0;
    }
    #snkr-home-close:hover { background: rgba(255,255,255,0.16); }
    #snkr-home-greeting {
      font-size: 24px; font-weight: 800; color: #fff; line-height: 1.25;
      letter-spacing: -0.02em;
    }
    #snkr-home-greeting .snkr-greeting-sub {
      display: block; font-size: 20px; font-weight: 700; opacity: 0.88; margin-top: 2px;
    }
    #snkr-home-body {
      flex: 1; overflow-y: auto; padding: 16px 14px;
      background: #F8FAFC; display: flex; flex-direction: column; gap: 10px;
    }
    #snkr-home-body::-webkit-scrollbar { width: 4px; }
    #snkr-home-body::-webkit-scrollbar-track { background: transparent; }
    #snkr-home-body::-webkit-scrollbar-thumb { background: #CBD5E1; border-radius: 4px; }
    #snkr-start-btn {
      width: 100%; padding: 16px 18px; background: rgba(255,255,255,0.86); border: 1px solid rgba(23,23,23,0.08);
      border-radius: 18px; cursor: pointer; outline: none;
      display: flex; align-items: center; justify-content: space-between;
      font-size: 14px; font-weight: 600; color: #171717; font-family: inherit;
      box-shadow: 0 10px 26px rgba(23,23,23,0.06);
      transition: box-shadow 0.15s, border-color 0.15s;
    }
    #snkr-start-btn:hover {
      border-color: var(--snkr-c, #79dfbc);
      box-shadow: 0 14px 28px rgba(23,23,23,0.08);
    }
    #snkr-start-btn-icon {
      width: 32px; height: 32px; border-radius: 50%;
      background: var(--snkr-c, #79dfbc); display: flex;
      align-items: center; justify-content: center; flex-shrink: 0;
    }
    .snkr-suggestions-grid {
      display: grid; grid-template-columns: 1fr 1fr; gap: 8px;
    }
    .snkr-home-chip {
      display: flex; flex-direction: column; align-items: flex-start;
      padding: 12px 12px 14px; border-radius: 14px;
      background: rgba(255,255,255,0.86); border: 1px solid rgba(23,23,23,0.08);
      cursor: pointer; font-family: inherit; text-align: left; outline: none;
      box-shadow: 0 10px 24px rgba(23,23,23,0.05);
      transition: box-shadow 0.15s, border-color 0.15s; gap: 6px;
    }
    .snkr-home-chip:hover { border-color: var(--snkr-c, #79dfbc); box-shadow: 0 14px 28px rgba(23,23,23,0.08); }
    .snkr-chip-icon {
      width: 34px; height: 34px; border-radius: 10px; background: rgba(var(--snkr-rgb, 121,223,188), 0.12);
      display: flex; align-items: center; justify-content: center;
      font-size: 17px; flex-shrink: 0; margin-bottom: 2px;
    }
    .snkr-chip-title { font-size: 12.5px; font-weight: 700; color: #111827; line-height: 1.3; }
    .snkr-chip-desc { font-size: 11.5px; color: #64748B; line-height: 1.35; }
    #snkr-home-branding {
      text-align: center; padding: 8px; font-size: 11px; color: #64748B;
      font-family: inherit; flex-shrink: 0; background: #F8FAFC;
    }
    #snkr-home-branding a { color: #0F172A; text-decoration: none; font-weight: 600; }

    /* ── Chat Screen ─────────────────── */
    #snkr-chat { display: none; flex-direction: column; flex: 1; min-height: 0; }
    #snkr-chat.active { display: flex; }

    /* Chat Header */
    #snkr-header {
      padding: 0 12px; height: 64px;
      display: flex; align-items: center; gap: 8px;
      border-bottom: 1px solid rgba(0,0,0,0.07); flex-shrink: 0;
      background: #fff; position: relative;
    }
    #snkr-back {
      background: #F1F5F9; border: none; cursor: pointer; color: #64748B;
      width: 32px; height: 32px; border-radius: 50%;
      display: flex; align-items: center; justify-content: center;
      padding: 0; outline: none; transition: background 0.15s; flex-shrink: 0;
    }
    #snkr-back:hover { background: #E2E8F0; }
    #snkr-avatar {
      width: 38px; height: 38px; border-radius: 50%; flex-shrink: 0;
      background: rgba(var(--snkr-rgb, 121,223,188), 0.12);
      border: 2px solid rgba(var(--snkr-rgb, 121,223,188), 0.24);
      display: flex; align-items: center; justify-content: center;
      font-size: 15px; font-weight: 700; color: #171717;
      overflow: hidden;
    }
    #snkr-avatar img { width: 100%; height: 100%; object-fit: cover; border-radius: 50%; }
    #snkr-hdr-info { flex: 1; min-width: 0; }
    #snkr-hdr-name {
      font-size: 14px; font-weight: 700; color: #111827;
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }
    #snkr-hdr-status {
      font-size: 11px; color: #64748B;
      display: flex; align-items: center; gap: 4px;
    }
    #snkr-hdr-status::before {
      content: ''; width: 7px; height: 7px; border-radius: 50%;
      background: #22c55e; display: inline-block; flex-shrink: 0;
    }
    #snkr-menu-wrap { position: relative; flex-shrink: 0; }
    #snkr-menu-btn {
      background: #F1F5F9; border: none; cursor: pointer; color: #64748B;
      width: 32px; height: 32px; border-radius: 50%;
      display: flex; align-items: center; justify-content: center;
      padding: 0; outline: none; transition: background 0.15s;
    }
    #snkr-menu-btn:hover { background: #E2E8F0; }
    #snkr-menu-dropdown {
      display: none; position: absolute; top: 40px; right: 0; z-index: 10;
      background: #fff; border: 1px solid rgba(0,0,0,0.08); border-radius: 16px;
      box-shadow: 0 18px 46px rgba(0,0,0,0.12); min-width: 210px; overflow: hidden;
    }
    #snkr-menu-dropdown.open { display: block; }
    .snkr-menu-item {
      display: flex; align-items: center; gap: 12px; padding: 13px 16px;
      cursor: pointer; font-size: 14px; color: #0F172A; font-family: inherit;
      background: transparent; border: none; width: 100%; text-align: left;
      outline: none; transition: background 0.1s;
    }
    .snkr-menu-item:hover { background: #F8FAFC; }
    .snkr-menu-item:not(:last-child) { border-bottom: 1px solid rgba(0,0,0,0.06); }
    .snkr-menu-item svg { flex-shrink: 0; }
    #snkr-close {
      background: #F1F5F9; border: none; cursor: pointer; color: #64748B;
      width: 32px; height: 32px; border-radius: 50%;
      display: flex; align-items: center; justify-content: center;
      padding: 0; outline: none; transition: background 0.15s; flex-shrink: 0;
    }
    #snkr-close:hover { background: #E2E8F0; }

    /* Messages */
    #snkr-messages {
      flex: 1; overflow-y: auto; padding: 16px 14px; display: flex;
      flex-direction: column; gap: 2px; background: #F8FAFC;
    }
    #snkr-messages::-webkit-scrollbar { width: 4px; }
    #snkr-messages::-webkit-scrollbar-track { background: transparent; }
    #snkr-messages::-webkit-scrollbar-thumb { background: #CBD5E1; border-radius: 4px; }

    .snkr-row { display: flex; flex-direction: column; gap: 3px; animation: snkr-in 0.18s ease both; margin-bottom: 8px; }
    @keyframes snkr-in { from { opacity:0; transform:translateY(5px); } to { opacity:1; transform:none; } }
    .snkr-row.user  { align-items: flex-end; }
    .snkr-row.agent { align-items: flex-start; }
    .snkr-row.error { align-items: flex-start; }
    .snkr-row-inner { display: flex; align-items: flex-end; gap: 8px; max-width: 88%; }
    .snkr-row.user  .snkr-row-inner { flex-direction: row-reverse; }
    .snkr-row.agent .snkr-row-inner { flex-direction: row; }
    .snkr-row.error .snkr-row-inner { flex-direction: row; }

    /* ── Message avatars ────────── */
    .snkr-msg-avatar {
      width: 28px; height: 28px; border-radius: 50%; flex-shrink: 0;
      display: flex; align-items: center; justify-content: center;
    }
    .snkr-agent-avatar { background: var(--snkr-c, #79dfbc); color: #fff; }
    .snkr-user-avatar  { background: #E2E8F0; color: #64748B; }

    .snkr-bubble {
      max-width: 100%; padding: 11px 15px; border-radius: 20px;
      font-size: 14px; line-height: 1.65; word-break: break-word;
    }
    .snkr-row.user .snkr-bubble {
      background: var(--snkr-c, #79dfbc); color: var(--snkr-fg, #fff); border-bottom-right-radius: 5px;
    }
    .snkr-row.agent .snkr-bubble {
      background: #F1F5F9; color: #0F172A; border-bottom-left-radius: 5px;
    }
    .snkr-row.error .snkr-bubble {
      background: #fef2f2; color: #991b1b; border: 1px solid #fecaca; border-radius: 12px;
    }
    .snkr-ts {
      font-size: 11px; color: #94A3B8; padding: 0 4px;
    }
    .snkr-row.user  .snkr-ts { text-align: right; padding-right: 36px; }
    .snkr-row.agent .snkr-ts { padding-left: 36px; }

    /* ── Bubble Rich Content ─────────── */
    .snkr-bubble p { margin: 0 0 7px; }
    .snkr-bubble p:last-child { margin-bottom: 0; }
    .snkr-bubble strong { font-weight: 600; }
    .snkr-bubble em { font-style: italic; }
    .snkr-bubble del { text-decoration: line-through; opacity: 0.65; }
    .snkr-bubble h1, .snkr-bubble h2, .snkr-bubble h3,
    .snkr-bubble h4, .snkr-bubble h5, .snkr-bubble h6 {
      font-weight: 700; color: #111827; margin: 12px 0 5px; line-height: 1.3;
    }
    .snkr-bubble h1:first-child, .snkr-bubble h2:first-child, .snkr-bubble h3:first-child { margin-top: 0; }
    .snkr-bubble h1 { font-size: 17px; }
    .snkr-bubble h2 { font-size: 15px; }
    .snkr-bubble h3 { font-size: 14px; }
    .snkr-bubble h4, .snkr-bubble h5, .snkr-bubble h6 { font-size: 13px; }
    .snkr-bubble ul, .snkr-bubble ol { margin: 4px 0 7px 18px; padding: 0; }
    .snkr-bubble li { margin: 3px 0; }
    .snkr-bubble blockquote {
      border-left: 3px solid var(--snkr-c, #79dfbc);
      padding: 6px 12px; margin: 8px 0; color: #64748B;
      font-style: italic; background: #F8FAFC; border-radius: 0 6px 6px 0;
    }
    .snkr-bubble hr { border: none; border-top: 1px solid #E2E8F0; margin: 10px 0; }
    .snkr-bubble code {
      background: rgba(0,0,0,0.07); padding: 2px 5px; border-radius: 4px;
      font-family: 'SF Mono', 'Fira Code', monospace; font-size: 12px;
    }
    .snkr-row.user .snkr-bubble code { background: rgba(0,0,0,0.12); }
    .snkr-pre { margin: 8px 0; border-radius: 10px; overflow: hidden; background: #0f172a; }
    .snkr-code-hdr {
      background: #1e293b; padding: 7px 12px;
      display: flex; align-items: center; justify-content: space-between;
    }
    .snkr-lang-tag {
      font-size: 11px; color: #64748b;
      font-family: 'SF Mono', 'Fira Code', monospace;
      text-transform: uppercase; letter-spacing: 0.06em;
    }
    .snkr-copy-btn {
      background: rgba(255,255,255,0.08); border: 1px solid rgba(255,255,255,0.12);
      color: #94a3b8; border-radius: 5px; padding: 2px 9px;
      font-size: 11px; cursor: pointer; font-family: inherit;
      transition: background 0.15s, color 0.15s;
    }
    .snkr-copy-btn:hover { background: rgba(255,255,255,0.18); color: #e2e8f0; }
    .snkr-bubble pre {
      background: #0f172a; color: #e2e8f0; padding: 12px 14px;
      font-family: 'SF Mono', 'Fira Code', monospace;
      font-size: 12px; overflow-x: auto; white-space: pre; line-height: 1.6;
    }
    .snkr-bubble pre code { background: none; padding: 0; color: inherit; font-size: inherit; }
    /* ── Charts: a headline figure, bars or a line, and the same figures as a table ──
       Colours come from the widget's own theme: the assistant layout's accents
       (--snkr-chart-*), otherwise the primary colour. */
    .snkr-chart { margin-top: 12px; display: flex; flex-direction: column; gap: 8px; min-width: 0; }
    /* an answer with a chart takes the full width, however short its text */
    .snkr-row-inner:has(.snkr-has-chart), .snkr-ai-col:has(> .snkr-has-chart) { width: 100%; min-width: 0; }
    .snkr-bubble.snkr-has-chart { flex: 1 1 auto; align-self: stretch; min-width: 0; box-sizing: border-box; }
    .snkr-chart [hidden] { display: none !important; }
    .snkr-chart-stat, .snkr-chart-card {
      position: relative; background: #fff; border: 1px solid var(--ai-border, #E2E8F0); border-radius: 10px; overflow: hidden;
    }
    .snkr-chart-stat { padding: 12px 14px 12px 17px; }
    .snkr-chart-stat::before {
      content: ""; position: absolute; left: 0; top: 0; bottom: 0; width: 3px;
      background: var(--snkr-chart-edge, var(--snkr-c, #79dfbc));
    }
    .snkr-chart-stat-value { font-size: 24px; line-height: 30px; font-weight: 700; color: var(--ai-ink, #0F172A); font-variant-numeric: tabular-nums; }
    .snkr-chart-stat-label { font-size: 13px; line-height: 18px; font-weight: 500; color: var(--ai-body, #334155); }
    .snkr-chart-stat-note { margin-top: 2px; font-size: 12px; line-height: 16px; color: var(--ai-muted, #64748B); }
    .snkr-chart-card { padding: 12px 12px 10px; }
    .snkr-chart-title { margin-bottom: 10px; font-size: 12px; line-height: 16px; font-weight: 600; color: var(--ai-ink, #0F172A); }
    .snkr-chart-legend { display: flex; flex-wrap: wrap; gap: 4px 12px; margin-bottom: 8px; font-size: 11px; color: var(--ai-muted, #64748B); }
    .snkr-chart-key { display: inline-flex; align-items: center; gap: 5px; }
    .snkr-chart-dot { display: inline-block; flex: none; width: 8px; height: 8px; border-radius: 50%; }
    .snkr-chart-body { display: flex; gap: 6px; height: 150px; margin-right: 10px; padding-top: 6px; }
    .snkr-chart-y { position: relative; flex: none; width: 34px; font-size: 10px; line-height: 12px; color: var(--ai-subtle, #94A3B8); font-variant-numeric: tabular-nums; }
    .snkr-chart-y span { position: absolute; right: 0; transform: translateY(50%); white-space: nowrap; }
    .snkr-chart-area { position: relative; flex: 1; min-width: 0; }
    .snkr-chart-line { position: absolute; left: 0; right: 0; border-top: 1px dashed var(--ai-border, #E2E8F0); }
    .snkr-chart-svg { position: absolute; left: 0; top: 0; width: 100%; height: 100%; overflow: visible; }
    .snkr-chart-stroke { fill: none; stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; }
    .snkr-chart-fill { stroke: none; opacity: 0.14; }
    .snkr-chart-cols { position: absolute; left: 0; top: 0; right: 0; bottom: 0; display: flex; align-items: flex-end; }
    .snkr-chart-col { flex: 1; min-width: 0; height: 100%; display: flex; align-items: flex-end; justify-content: center; gap: 1px; }
    .snkr-chart-col:hover { background: rgba(15, 23, 42, 0.04); }
    /* a column's bars share about three quarters of it; --snkr-chart-n is the number of series */
    .snkr-chart-bar { flex: none; width: calc(76% / var(--snkr-chart-n, 1)); max-width: 28px; border-radius: 3px 3px 0 0; transition: opacity 0.15s; }
    .snkr-chart-cols.dense .snkr-chart-bar { width: calc(100% / var(--snkr-chart-n, 1)); border-radius: 0; }
    .snkr-chart-cols:hover .snkr-chart-bar { opacity: 0.45; }
    .snkr-chart-cols .snkr-chart-col:hover .snkr-chart-bar { opacity: 1; }
    .snkr-chart-bar.s0 { background: var(--snkr-chart-b1, var(--snkr-c, #79dfbc)); }
    .snkr-chart-dot.s0 { background: var(--snkr-chart-c1, var(--snkr-c, #79dfbc)); }
    .snkr-chart-bar.s1, .snkr-chart-dot.s1 { background: var(--snkr-chart-c2, var(--snkr-cd, #2d8b69)); }
    .snkr-chart-bar.s2, .snkr-chart-dot.s2 { background: var(--snkr-chart-c3, #94A3B8); }
    .snkr-chart-bar.s3, .snkr-chart-dot.s3 { background: var(--snkr-chart-c4, #CBD5E1); }
    .snkr-chart-stroke.s0 { stroke: var(--snkr-chart-c1, var(--snkr-c, #79dfbc)); }
    .snkr-chart-stroke.s1 { stroke: var(--snkr-chart-c2, var(--snkr-cd, #2d8b69)); }
    .snkr-chart-stroke.s2 { stroke: var(--snkr-chart-c3, #94A3B8); }
    .snkr-chart-stroke.s3 { stroke: var(--snkr-chart-c4, #CBD5E1); }
    .snkr-chart-fill.s0 { fill: var(--snkr-chart-c1, var(--snkr-c, #79dfbc)); }
    .snkr-chart-tip {
      position: absolute; top: 0; z-index: 2; transform: translate(-50%, -6px); pointer-events: none;
      padding: 6px 8px; background: #fff; border: 1px solid var(--ai-border, #E2E8F0); border-radius: 8px;
      box-shadow: 0 6px 16px rgba(15, 23, 42, 0.12); font-size: 11px; line-height: 16px; white-space: nowrap; color: var(--ai-body, #334155);
    }
    .snkr-chart-tip-label { font-weight: 600; color: var(--ai-ink, #0F172A); }
    .snkr-chart-tip-row { display: flex; align-items: center; gap: 5px; }
    .snkr-chart-x { display: flex; height: 16px; margin: 4px 10px 0 40px; font-size: 10px; line-height: 16px; color: var(--ai-subtle, #94A3B8); }
    .snkr-chart-xl { position: relative; flex: 1; min-width: 0; }
    .snkr-chart-xl span { position: absolute; left: 50%; transform: translateX(-50%); white-space: nowrap; }
    /* the table sits in the chart's card, without a frame of its own */
    .snkr-bubble .snkr-chart-card .snkr-table-wrap.snkr-chart-table { margin: 0 -12px -10px !important; border: 0 !important; border-radius: 0 !important; }
    .snkr-chart-title + .snkr-chart-table { border-top: 1px solid var(--ai-border, #E2E8F0) !important; }
    .snkr-chart-table:not(.all) tr.snkr-chart-more { display: none; }
    .snkr-chart-rows, .snkr-chart-toggle {
      background: none; border: 0; cursor: pointer; font: inherit; font-size: 12px; line-height: 16px; font-weight: 600;
      color: var(--snkr-chart-c1, var(--snkr-cd, #2d8b69));
    }
    .snkr-chart-rows { display: block; width: 100%; padding: 8px; border-top: 1px solid var(--ai-border, #E2E8F0); text-align: center; }
    .snkr-chart-toggle { align-self: flex-start; padding: 0 2px; }
    .snkr-chart-rows:hover, .snkr-chart-toggle:hover { text-decoration: underline; }
    .snkr-table-wrap { overflow-x: auto; margin: 8px 0; border-radius: 8px; border: 1px solid #E2E8F0; }
    .snkr-bubble table { border-collapse: collapse; width: 100%; font-size: 13px; }
    .snkr-bubble th, .snkr-bubble td { border-bottom: 1px solid #E2E8F0; padding: 7px 11px; text-align: left; white-space: nowrap; }
    .snkr-bubble th { background: #F8FAFC; font-weight: 600; color: #0F172A; border-bottom: 2px solid #E2E8F0; }
    .snkr-bubble tr:last-child td { border-bottom: none; }
    .snkr-bubble tr:nth-child(even) td { background: #F1F5F9; }
    .snkr-img { max-width: 100%; border-radius: 8px; margin: 6px 0; display: block; cursor: zoom-in; border: 1px solid #E2E8F0; }
    .snkr-img-gate { display: inline-flex; align-items: center; gap: 6px; max-width: 100%; margin: 6px 0; padding: 6px 10px; border: 1px solid #E2E8F0; border-radius: 8px; background: #F8FAFC; font-size: 12px; color: #64748B; word-break: break-all; }
    .snkr-img-show { flex-shrink: 0; border: none; background: none; padding: 0; font: inherit; font-weight: 600; color: #0F172A; text-decoration: underline; cursor: pointer; }
    .snkr-bubble a { color: #0F172A; text-decoration: none; border-bottom: 1px solid var(--snkr-c, #79dfbc); }
    .snkr-bubble a:hover { text-decoration: underline; }

    /* ── Streaming cursor ────────────── */
    .snkr-bubble.streaming::after {
      content: '▋'; display: inline;
      animation: snkr-blink 0.7s step-end infinite;
      color: var(--snkr-c, #79dfbc); font-size: 0.85em; margin-left: 1px;
    }
    @keyframes snkr-blink { 0%,100%{opacity:1} 50%{opacity:0} }

    /* ── Typing indicator ────────────── */
    #snkr-typing {
      display: flex; align-items: center; gap: 4px; padding: 12px 15px;
      background: #F1F5F9; border-radius: 20px; border-bottom-left-radius: 5px;
      width: fit-content;
    }
    #snkr-typing span {
      width: 7px; height: 7px; border-radius: 50%; background: #94A3B8; display: inline-block;
    }
    #snkr-typing span:nth-child(1) { animation: snkr-dot 1.2s -0.32s infinite ease-in-out; }
    #snkr-typing span:nth-child(2) { animation: snkr-dot 1.2s -0.16s infinite ease-in-out; }
    #snkr-typing span:nth-child(3) { animation: snkr-dot 1.2s 0s    infinite ease-in-out; }
    @keyframes snkr-dot {
      0%,80%,100% { transform: scale(0.6); background: #9ca3af; }
      40%         { transform: scale(1);   background: var(--snkr-c, #79dfbc); }
    }

    /* ── Footer ──────────────────────── */
    #snkr-footer {
      padding: 10px 14px 14px; background: #fff;
      border-top: 1px solid rgba(0,0,0,0.07); flex-shrink: 0;
    }
    #snkr-input-box {
      border: 1.5px solid rgba(0,0,0,0.12); border-radius: 18px; background: #fff;
      transition: border-color 0.15s, box-shadow 0.15s; overflow: hidden;
    }
    #snkr-input-box:focus-within {
      border-color: var(--snkr-c, #79dfbc);
      box-shadow: 0 0 0 3px rgba(var(--snkr-rgb,121,223,188),0.14);
    }
    #snkr-input {
      display: block; width: 100%; border: none; outline: none; background: transparent;
      font-family: 'Avenir Next', 'Inter', system-ui, sans-serif; font-size: 14px; color: #0F172A;
      resize: none; max-height: 120px; min-height: 22px; line-height: 1.5;
      padding: 14px 16px 6px;
    }
    #snkr-input::placeholder { color: #94A3B8; }
    #snkr-input:disabled { opacity: 0.6; cursor: not-allowed; }
    #snkr-footer-row {
      display: flex; align-items: center; justify-content: space-between;
      padding: 4px 8px 6px; gap: 4px;
    }
    #snkr-footer-actions { display: flex; align-items: center; gap: 6px; }
    #snkr-send {
      width: 34px; height: 34px; border-radius: 50%; border: none;
      background: #d8d0c3; cursor: pointer;
      display: flex; align-items: center; justify-content: center;
      padding: 0; flex-shrink: 0; outline: none;
      transition: background 0.15s, transform 0.15s, box-shadow 0.15s;
    }
    #snkr-send.snkr-send-active {
      background: var(--snkr-c, #79dfbc);
      box-shadow: 0 2px 10px rgba(var(--snkr-rgb,121,223,188),0.35);
    }
    #snkr-send.snkr-send-active:hover { transform: scale(1.08); }
    #snkr-send:disabled { opacity: 0.4; cursor: not-allowed; }

    /* ── Branding ────────────────────── */
    #snkr-branding {
      text-align: center; padding: 6px 0 2px; font-size: 11px; color: #94A3B8;
      font-family: 'Avenir Next', 'Inter', system-ui, sans-serif; flex-shrink: 0;
    }
    #snkr-branding a { color: #0F172A; text-decoration: none; font-weight: 600; }
    #snkr-branding a:hover { text-decoration: underline; }

    /* ── Loading skeleton ────────────── */
    #snkr-loading {
      flex: 1; display: flex; align-items: center; justify-content: center;
      background: #F8FAFC; flex-direction: column; gap: 12px;
    }
    .snkr-sk { background: #e5e7eb; border-radius: 8px; animation: snkr-sk 1.4s ease-in-out infinite; }
    @keyframes snkr-sk { 0%,100%{opacity:0.5} 50%{opacity:1} }

    /* ── Notification badge ──────────── */
    #snkr-badge {
      position: absolute; top: -6px; right: -6px; width: 20px; height: 20px;
      border-radius: 50%; background: #ef4444; color: #fff; font-size: 11px; font-weight: 700;
      display: none; align-items: center; justify-content: center;
      border: 2px solid #fff; pointer-events: none;
      animation: snkr-badge-in 0.25s cubic-bezier(0.34,1.56,0.64,1) both;
    }
    #snkr-badge.show { display: flex; }
    @keyframes snkr-badge-in { from { transform: scale(0); } to { transform: scale(1); } }

    /* ── Sherlock investigation panel ── */
    .snkr-sherlock { margin-bottom: 10px; display: flex; flex-direction: column; gap: 3px; align-self: flex-start; max-width: 92%; }
    .snkr-sherlock-hdr {
      font-size: 10px; font-weight: 600; color: #9ca3af; letter-spacing: 0.06em;
      text-transform: uppercase; padding: 0 4px; margin-bottom: 1px;
    }
    .snkr-sherlock-step {
      display: flex; align-items: center; gap: 8px; padding: 6px 11px; border-radius: 10px;
      background: #eef2ff; border: 1px solid #c7d2fe; font-size: 12px; color: #4338ca;
      animation: snkr-in 0.2s ease both;
    }
    .snkr-sherlock-step.done { background: #f0fdf4; border-color: #bbf7d0; color: #166534; }
    .snkr-sherlock-dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; background: #6366f1; animation: snkr-sdot 1s ease-in-out infinite; }
    .snkr-sherlock-step.done .snkr-sherlock-dot { background: #22c55e; animation: none; }
    .snkr-sherlock-ms { margin-left: auto; font-size: 10px; color: #9ca3af; flex-shrink: 0; padding-left: 8px; }
    @keyframes snkr-sdot { 0%,100% { opacity:1; transform:scale(1); } 50% { opacity:0.35; transform:scale(0.7); } }

    /* ── Pioneer notification ────────── */
    .snkr-pioneer {
      padding: 12px 14px; border-radius: 12px; margin-bottom: 4px;
      background: linear-gradient(135deg, #fef9c3 0%, #fef08a 100%);
      border: 1px solid #fde047; font-size: 12px; color: #713f12; line-height: 1.5;
      display: flex; align-items: flex-start; gap: 10px;
      animation: snkr-in 0.3s ease both;
    }
    .snkr-pioneer-icon { font-size: 18px; flex-shrink: 0; }
    .snkr-pioneer-body { flex: 1; }
    .snkr-pioneer-body strong { display: block; font-weight: 700; font-size: 12.5px; margin-bottom: 2px; }
    .snkr-pioneer-close {
      background: none; border: none; cursor: pointer; padding: 0; outline: none;
      font-size: 13px; color: #92400e; opacity: 0.6; flex-shrink: 0; line-height: 1;
    }
    .snkr-pioneer-close:hover { opacity: 1; }

    /* ── HITL: Approval card ─────────── */
    .snkr-approval-card{background:#fffbeb;border:1px solid #fde68a;border-radius:10px;padding:12px;margin:8px 0;}
    .snkr-approval-header{font-size:12px;font-weight:600;color:#92400e;margin-bottom:6px;}
    .snkr-approval-header code{background:#fef3c7;padding:1px 4px;border-radius:4px;}
    .snkr-approval-args{font-size:11px;background:#fff;border:1px solid #e5e7eb;border-radius:6px;padding:8px;overflow:auto;max-height:120px;margin-bottom:8px;color:#374151;}
    .snkr-approval-actions{display:flex;gap:8px;}
    .snkr-approval-btn{padding:5px 14px;border-radius:6px;border:none;cursor:pointer;font-size:12px;font-weight:500;}
    .snkr-approve{background:#16a34a;color:#fff;}
    .snkr-approve:hover{background:#15803d;}
    .snkr-approve:disabled{background:#86efac;cursor:not-allowed;}
    .snkr-reject{background:#ef4444;color:#fff;}
    .snkr-reject:hover{background:#dc2626;}
    .snkr-reject:disabled{background:#fca5a5;cursor:not-allowed;}
    .snkr-approval-done{font-size:12px;color:#6b7280;font-style:italic;}

    /* ── HITL: Handoff banner ─────────── */
    .snkr-handoff-banner{background:#f0fdf4;border:1px solid #bbf7d0;border-radius:10px;padding:10px 14px;margin:8px 0;font-size:13px;color:#166534;display:flex;align-items:center;gap:8px;}
    .snkr-handoff-icon{font-size:16px;}
    .snkr-system-note{font-size:12px;color:#6b7280;text-align:center;padding:8px;font-style:italic;}

    /* ── Ambient probe bubble ────────── */
    #snkr-probe {
      position: fixed; bottom: 108px; right: 28px; z-index: 2147483645;
      max-width: 240px; padding: 11px 15px 11px 14px;
      background: #1e293b; color: #f8fafc; border-radius: 16px 16px 4px 16px;
      font-size: 13px; font-weight: 500; line-height: 1.45;
      box-shadow: 0 8px 28px rgba(0,0,0,0.22); cursor: pointer; font-family: inherit;
      animation: snkr-slidein 0.3s cubic-bezier(0.34,1.4,0.64,1) both; display: none;
    }
    #snkr-probe.show { display: block; }
    #snkr-probe::after {
      content: ''; position: absolute; bottom: -6px; right: 20px;
      border-left: 6px solid transparent; border-right: 6px solid transparent; border-top: 6px solid #1e293b;
    }

    /* ── History ─────────────────────── */
    #snkr-history-section { margin-top: 12px; }
    .snkr-history-label-row { display: flex; align-items: center; justify-content: space-between; margin-bottom: 6px; padding: 0 4px; }
    .snkr-history-label { font-size: 11px; font-weight: 600; color: rgba(0,0,0,0.38); text-transform: uppercase; letter-spacing: .06em; }
    .snkr-history-viewall { font-size: 11px; font-weight: 600; color: var(--snkr-c, #79dfbc); background: none; border: none; cursor: pointer; padding: 0; font-family: inherit; filter: brightness(0.75); transition: opacity .15s; }
    .snkr-history-viewall:hover { opacity: 0.7; }
    .snkr-history-empty { font-size: 12px; color: rgba(0,0,0,0.3); text-align: center; padding: 14px 8px; font-style: italic; }
    .snkr-history-item { display: flex; align-items: center; gap: 10px; padding: 9px 10px; border-radius: 12px; cursor: pointer; transition: background .15s; border: none; background: none; width: 100%; text-align: left; font-family: inherit; }
    .snkr-history-item:hover { background: rgba(0,0,0,0.05); }
    .snkr-history-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--snkr-c); flex-shrink: 0; opacity: 0.8; }
    .snkr-history-content { flex: 1; min-width: 0; }
    .snkr-history-preview { font-size: 13px; color: #111; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; font-weight: 500; }
    .snkr-history-time { font-size: 11px; color: rgba(0,0,0,0.38); margin-top: 1px; }
    .snkr-history-chevron { opacity: 0.25; flex-shrink: 0; }

    /* ── Voice recording UI ──────────── */
    #snkr-rec-indicator {
      display: none; align-items: center; gap: 6px;
      padding: 6px 12px; background: #fef2f2; border-radius: 20px;
      font-size: 11.5px; font-weight: 600; color: #ef4444; flex-shrink: 0;
    }
    #snkr-rec-indicator.show { display: flex; }
    #snkr-rec-timer { font-variant-numeric: tabular-nums; min-width: 28px; }
    .snkr-rec-wave { display: flex; align-items: center; gap: 2px; }
    .snkr-rec-wave span {
      display: inline-block; width: 3px; border-radius: 2px; background: #ef4444;
      animation: snkr-wave 0.9s ease-in-out infinite;
    }
    .snkr-rec-wave span:nth-child(1) { height: 8px; animation-delay: 0s; }
    .snkr-rec-wave span:nth-child(2) { height: 14px; animation-delay: .15s; }
    .snkr-rec-wave span:nth-child(3) { height: 10px; animation-delay: .3s; }
    .snkr-rec-wave span:nth-child(4) { height: 16px; animation-delay: .45s; }
    .snkr-rec-wave span:nth-child(5) { height: 8px; animation-delay: .6s; }
    @keyframes snkr-wave { 0%,100%{transform:scaleY(0.5)} 50%{transform:scaleY(1)} }

    /* ── Audio message bubble ─────────── */
    .snkr-audio-msg { display: flex; align-items: center; gap: 8px; padding: 4px 0; }
    .snkr-audio-msg audio { height: 32px; outline: none; max-width: 200px; }
    .snkr-audio-label { font-size: 11px; color: rgba(23,23,23,0.5); white-space: nowrap; }

    /* ── Privacy bar ─────────────────── */
    #snkr-privacy-bar {
      display: none; align-items: center; justify-content: space-between; gap: 8px;
      padding: 8px 14px; background: #F1F5F9; border-bottom: 1px solid rgba(0,0,0,0.07);
      font-size: 11.5px; color: #64748B; flex-shrink: 0;
    }
    #snkr-privacy-bar.show { display: flex; }
    #snkr-privacy-bar a { color: #0F172A; font-weight: 600; text-decoration: none; border-bottom: 1px solid currentColor; }
    #snkr-privacy-bar a:hover { opacity: 0.7; }
    #snkr-privacy-close {
      background: none; border: none; cursor: pointer; color: #8a8175; padding: 2px;
      display: flex; align-items: center; border-radius: 4px; outline: none;
      transition: background .15s, color .15s; flex-shrink: 0;
    }
    #snkr-privacy-close:hover { background: rgba(23,23,23,0.08); color: #171717; }

    /* ── Page context bar (page-context-awareness UI) ── */
    /* A contained pill, not an edge-to-edge bar — on the chat screen it sits
       inside the footer, directly above the input; on the home screen it
       needs its own horizontal margin since it isn't nested in a padded
       container there. */
    .snkr-ctx-bar {
      display: none; flex-direction: column; flex-shrink: 0;
      background: rgba(var(--snkr-rgb,121,223,188),0.08);
      border: 1px solid rgba(var(--snkr-rgb,121,223,188),0.25);
      border-radius: 12px; margin: 0 14px 8px; overflow: hidden;
    }
    #snkr-footer .snkr-ctx-bar { margin-left: 0; margin-right: 0; }
    .snkr-ctx-bar.show { display: flex; }
    .snkr-ctx-bar-row { display: flex; align-items: center; gap: 8px; padding: 7px 12px; }
    .snkr-ctx-summary {
      flex: 1; display: flex; align-items: center; gap: 8px; min-width: 0;
      background: none; border: none; cursor: pointer; padding: 0; outline: none;
      font-family: inherit; text-align: left;
    }
    .snkr-ctx-icon { flex-shrink: 0; display: flex; color: var(--snkr-cd, #2d8b69); }
    .snkr-ctx-label {
      flex: 1; min-width: 0; font-size: 12.5px; font-weight: 600; color: #0F172A;
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }
    .snkr-ctx-chevron { flex-shrink: 0; display: flex; color: #64748B; transition: transform .15s ease; }
    .snkr-ctx-bar.open .snkr-ctx-chevron { transform: rotate(90deg); }
    .snkr-ctx-close {
      flex-shrink: 0; background: none; border: none; cursor: pointer; padding: 2px;
      display: flex; align-items: center; border-radius: 4px; color: #94A3B8; outline: none;
      transition: background .15s, color .15s;
    }
    .snkr-ctx-close:hover { background: rgba(0,0,0,0.08); color: #171717; }
    .snkr-ctx-detail {
      display: none; flex-direction: column; gap: 4px; padding: 0 12px 10px 34px;
      animation: snkr-in .15s ease both;
    }
    .snkr-ctx-bar.open .snkr-ctx-detail { display: flex; }
    .snkr-ctx-row { display: flex; gap: 6px; font-size: 11.5px; line-height: 1.4; }
    .snkr-ctx-row-k { color: #64748B; flex-shrink: 0; }
    .snkr-ctx-row-v { color: #171717; font-weight: 500; overflow-wrap: anywhere; }

    /* ── Chat chips (in-chat suggestions) */
    #snkr-chat-chips {
      display: none; padding: 0 16px 10px; flex-direction: column; gap: 8px; flex-shrink: 0;
    }
    #snkr-chat-chips.show { display: flex; }
    .snkr-chat-chips-label {
      font-size: 11px; font-weight: 600; color: rgba(0,0,0,0.3); text-transform: uppercase;
      letter-spacing: .06em; padding: 0 2px;
    }
    .snkr-chat-chips-row { display: flex; flex-wrap: wrap; gap: 6px; }
    .snkr-chat-chip-btn {
      display: inline-flex; align-items: center; gap: 6px; padding: 8px 14px;
      border-radius: 20px; border: 1.5px solid rgba(var(--snkr-rgb,121,223,188),0.35);
      background: rgba(var(--snkr-rgb,121,223,188),0.07); cursor: pointer; font-family: inherit;
      font-size: 13px; font-weight: 500; color: #171717; outline: none;
      transition: background .15s, border-color .15s; white-space: nowrap;
    }
    .snkr-chat-chip-btn:hover {
      background: rgba(var(--snkr-rgb,121,223,188),0.15);
      border-color: rgba(var(--snkr-rgb,121,223,188),0.6);
    }

    /* ── Attach + Mic buttons ────────── */
    #snkr-attach-btn, #snkr-mic-btn {
      width: 30px; height: 30px; border-radius: 50%; border: none;
      background: transparent; cursor: pointer;
      display: flex; align-items: center; justify-content: center;
      padding: 0; flex-shrink: 0; outline: none; color: #94A3B8;
      transition: background .15s, color .15s;
    }
    #snkr-attach-btn:hover, #snkr-mic-btn:hover { background: #F1F5F9; color: #0F172A; }
    #snkr-mic-btn.recording {
      color: #ef4444; background: #fef2f2;
      animation: snkr-mic-pulse 1s ease-in-out infinite;
    }
    @keyframes snkr-mic-pulse { 0%,100%{opacity:1} 50%{opacity:0.5} }

    /* ── File preview chip ───────────── */
    #snkr-file-preview { display: none; padding: 8px 16px 0; }
    #snkr-file-preview.show { display: flex; }
    .snkr-file-chip {
      display: inline-flex; align-items: center; gap: 8px; padding: 6px 10px;
      border-radius: 10px; background: #F1F5F9; border: 1px solid rgba(0,0,0,0.08);
      font-size: 12px; color: #0F172A; max-width: 100%;
    }
    .snkr-file-chip-icon { flex-shrink: 0; color: #64748B; }
    .snkr-file-chip-name {
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
      max-width: 180px; font-weight: 500;
    }
    .snkr-file-remove {
      background: none; border: none; cursor: pointer; padding: 0; outline: none;
      color: #9e9690; display: flex; align-items: center; transition: color .15s; flex-shrink: 0;
    }
    .snkr-file-remove:hover { color: #ef4444; }

    /* ── End-chat banner ─────────────── */
    .snkr-ended-wrap {
      display: flex; flex-direction: column; align-items: center;
      padding: 24px 20px; text-align: center; animation: snkr-in .25s ease both;
    }
    .snkr-ended-ring {
      width: 44px; height: 44px; border-radius: 50%; background: #F1F5F9;
      display: flex; align-items: center; justify-content: center;
      margin-bottom: 12px; color: #64748B;
    }
    .snkr-ended-title { font-size: 14px; font-weight: 700; color: #0F172A; margin-bottom: 4px; }
    .snkr-ended-sub { font-size: 13px; color: #64748B; margin-bottom: 16px; }
    .snkr-restart-btn {
      display: inline-flex; align-items: center; gap: 8px; padding: 10px 20px;
      border-radius: 14px; border: 1.5px solid rgba(var(--snkr-rgb,121,223,188),0.4);
      background: rgba(var(--snkr-rgb,121,223,188),0.08); cursor: pointer;
      font-family: inherit; font-size: 13px; font-weight: 600; color: #171717; outline: none;
      transition: background .15s, border-color .15s;
    }
    .snkr-restart-btn:hover {
      background: rgba(var(--snkr-rgb,121,223,188),0.16);
      border-color: rgba(var(--snkr-rgb,121,223,188),0.6);
    }
    .snkr-divider-line {
      display: flex; align-items: center; gap: 10px; width: 100%;
      margin: 8px 0 4px; padding: 0 16px;
    }
    .snkr-divider-line::before, .snkr-divider-line::after {
      content: ''; flex: 1; height: 1px; background: rgba(23,23,23,0.08);
    }
    .snkr-divider-line span { font-size: 11px; color: #9e9690; white-space: nowrap; }

    /* ── Menu item: danger ───────────── */
    .snkr-menu-item-danger { color: #c0392b; }
    .snkr-menu-item-danger:hover { background: #fff5f5; }
    .snkr-menu-separator { height: 1px; background: rgba(23,23,23,0.06); margin: 3px 0; }

    /* ── History overlay ─────────────── */
    #snkr-hist-overlay {
      position: absolute; inset: 0; z-index: 30; background: #F8FAFC;
      display: none; flex-direction: column; border-radius: 24px; overflow: hidden;
    }
    #snkr-hist-overlay.open {
      display: flex;
      animation: snkr-slidein .22s cubic-bezier(0.34,1.4,0.64,1) both;
    }
    #snkr-hist-overlay-hdr {
      padding: 0 14px; height: 64px; display: flex; align-items: center; gap: 10px;
      border-bottom: 1px solid rgba(0,0,0,0.07); flex-shrink: 0; background: #fff;
    }
    #snkr-hist-overlay-back {
      background: #F1F5F9; border: none; cursor: pointer; color: #64748B;
      width: 32px; height: 32px; border-radius: 50%;
      display: flex; align-items: center; justify-content: center;
      padding: 0; outline: none; transition: background .15s; flex-shrink: 0;
    }
    #snkr-hist-overlay-back:hover { background: #E2E8F0; }
    #snkr-hist-overlay-title { font-size: 14px; font-weight: 700; color: #0F172A; flex: 1; }
    #snkr-hist-overlay-body { flex: 1; overflow-y: auto; padding: 10px 12px; }
    #snkr-hist-overlay-body::-webkit-scrollbar { width: 4px; }
    #snkr-hist-overlay-body::-webkit-scrollbar-thumb { background: #CBD5E1; border-radius: 4px; }
    .snkr-hist-ol-empty {
      text-align: center; padding: 48px 20px; color: #94A3B8; font-size: 13px;
    }
    .snkr-hist-ol-item {
      display: flex; align-items: center; gap: 10px; padding: 10px 12px;
      border-radius: 14px; cursor: pointer; background: none; border: none;
      width: 100%; text-align: left; font-family: inherit; transition: background .15s;
    }
    .snkr-hist-ol-item:hover { background: #F1F5F9; }
    .snkr-hist-ol-dot {
      width: 38px; height: 38px; border-radius: 50%; flex-shrink: 0;
      background: rgba(var(--snkr-rgb,121,223,188),0.12);
      display: flex; align-items: center; justify-content: center; color: #64748B;
    }
    .snkr-hist-ol-content { flex: 1; min-width: 0; }
    .snkr-hist-ol-preview {
      font-size: 13px; font-weight: 600; color: #111827;
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }
    .snkr-hist-ol-time { font-size: 11px; color: #9e9690; margin-top: 2px; }
    .snkr-hist-ol-chevron { opacity: 0.22; flex-shrink: 0; }

    /* ── Assistant layout (theme layout: "assistant") ──────────────────────
       A help panel: gradient accents taken from --snkr-ai-grad, a greeting with
       starter questions by category, and step-by-step answers with buttons. */
    #snkr-panel.snkr-assistant {
      --ai-ink: #181D27; --ai-body: #414651; --ai-muted: #717680; --ai-subtle: #A4A7AE;
      --ai-border: #E9EAEB; --ai-border-strong: #D5D7DA; --ai-hover: #FAFAFA;
      --ai-step-bg: #EFEDFD; --ai-step-fg: #5B4FD6; --ai-chip-bg: #F4F3FF; --ai-link: #2B5BD7;
      background: #fff; border-radius: 16px; color: var(--ai-body);
    }
    .snkr-assistant::before {
      content: ""; position: absolute; top: 0; left: 0; right: 0; height: 3px; z-index: 2;
      background: var(--snkr-ai-line);
    }
    .snkr-assistant #snkr-chat { position: relative; }
    .snkr-assistant #snkr-header { height: 56px; padding: 3px 8px 0 16px; gap: 8px; border-bottom-color: var(--ai-border); }
    .snkr-assistant #snkr-back, .snkr-assistant #snkr-menu-wrap, .snkr-assistant #snkr-attach-btn,
    .snkr-assistant .snkr-ts, .snkr-assistant #snkr-privacy-bar { display: none !important; }
    .snkr-assistant #snkr-avatar { width: 24px; height: 24px; background: none; border: 0; border-radius: 0; overflow: visible; }
    .snkr-assistant #snkr-avatar svg { width: 24px; height: 24px; }
    .snkr-assistant #snkr-hdr-info { flex: 0 1 auto; display: flex; align-items: center; gap: 8px; }
    .snkr-assistant #snkr-hdr-name { font-size: 16px; font-weight: 600; color: var(--ai-ink); }
    .snkr-assistant #snkr-hdr-status {
      font-size: 11px; font-weight: 600; line-height: 18px; color: #535862;
      background: #F5F5F5; border-radius: 999px; padding: 0 8px; margin: 0;
    }
    .snkr-assistant #snkr-hdr-status::before { display: none; }
    .snkr-ai-hdr-btn, .snkr-assistant #snkr-close {
      width: 32px; height: 32px; border-radius: 8px; border: 0; background: transparent; color: #717680;
      display: inline-flex; align-items: center; justify-content: center; cursor: pointer; padding: 0; outline: none;
      transition: background-color 0.12s ease, color 0.12s ease;
    }
    #snkr-ai-new { margin-left: auto; }
    /* with a history button, it is the first one and takes the free space */
    #snkr-ai-hist { margin-left: auto; }
    #snkr-ai-hist ~ #snkr-ai-new, #snkr-ai-hist ~ #snkr-ai-wide { margin-left: 0; }
    .snkr-ai-hdr-btn[hidden] { display: none; }
    .snkr-ai-hdr-btn:hover, .snkr-ai-hdr-btn:focus-visible,
    .snkr-assistant #snkr-close:hover, .snkr-assistant #snkr-close:focus-visible { background: #F5F5F5; color: var(--ai-ink); }
    .snkr-assistant #snkr-close { margin-left: 2px; }
    #snkr-ai-new[hidden] + #snkr-ai-wide { margin-left: auto; }
    #snkr-ai-hist ~ #snkr-ai-new[hidden] + #snkr-ai-wide { margin-left: 0; }
    /* recent chats: a drawer from the left edge over the dimmed panel */
    #snkr-ai-scrim {
      position: absolute; inset: 0; z-index: 20; background: rgba(24,29,39,0.2); border-radius: inherit;
      opacity: 0; visibility: hidden; transition: opacity 0.2s ease, visibility 0.2s;
    }
    #snkr-ai-drawer {
      position: absolute; top: 0; bottom: 0; left: 0; z-index: 21; width: 288px; max-width: 100%;
      display: flex; flex-direction: column; background: #fff; border-right: 1px solid var(--ai-border);
      border-radius: 16px 0 0 16px; box-shadow: 0 12px 28px -6px rgba(10,13,18,0.16), 0 4px 8px -4px rgba(10,13,18,0.06);
      transform: translateX(-100%); visibility: hidden; transition: transform 0.2s ease-in, visibility 0.2s;
    }
    #snkr-ai-drawer.open { transform: none; visibility: visible; transition: transform 0.25s ease-out, visibility 0s; }
    #snkr-ai-drawer.open ~ #snkr-ai-scrim, #snkr-ai-scrim.open { opacity: 1; visibility: visible; }
    .snkr-ai-dr-head { flex: none; display: flex; align-items: center; gap: 8px; height: 56px; padding: 0 12px 0 16px; border-bottom: 1px solid var(--ai-border); color: var(--ai-muted); }
    .snkr-ai-dr-head h3 { margin: 0; font-size: 14px; font-weight: 600; color: var(--ai-ink); }
    .snkr-ai-dr-head .snkr-ai-hdr-btn { margin-left: auto; }
    .snkr-ai-dr-new { flex: none; padding: 8px; }
    .snkr-ai-dr-new button {
      display: flex; align-items: center; justify-content: center; gap: 8px; width: 100%; height: 36px;
      font: inherit; font-size: 13px; font-weight: 500; color: var(--ai-ink); background: #fff;
      border: 1px solid var(--ai-border-strong); border-radius: 8px; cursor: pointer;
    }
    .snkr-ai-dr-new button svg { color: #535862; }
    .snkr-ai-dr-new button:hover, .snkr-ai-dr-new button:focus-visible { background: var(--ai-hover); }
    .snkr-ai-dr-body { flex: 1; min-height: 0; overflow-y: auto; padding: 0 8px 8px; }
    .snkr-ai-dr-group { padding: 8px 8px 4px; font-size: 12px; font-weight: 500; color: var(--ai-muted); }
    .snkr-ai-dr-list { list-style: none; margin: 0; padding: 0; }
    .snkr-ai-dr-row { display: flex; align-items: center; border-radius: 8px; }
    .snkr-ai-dr-row:hover, .snkr-ai-dr-row.is-current { background: #F5F5F5; }
    .snkr-ai-dr-open {
      flex: 1; min-width: 0; padding: 6px 4px 6px 8px; text-align: left; background: transparent; border: 0;
      border-radius: 8px; cursor: pointer; font: inherit;
    }
    .snkr-ai-dr-title, .snkr-ai-dr-meta { display: block; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
    .snkr-ai-dr-title { font-size: 13px; font-weight: 500; color: var(--ai-ink); }
    .snkr-ai-dr-meta { font-size: 12px; color: var(--ai-muted); }
    .snkr-ai-dr-del {
      flex: none; display: inline-flex; align-items: center; justify-content: center; width: 28px; height: 28px; margin-right: 4px;
      background: transparent; border: 0; border-radius: 6px; color: var(--ai-muted); cursor: pointer; opacity: 0;
    }
    .snkr-ai-dr-row:hover .snkr-ai-dr-del, .snkr-ai-dr-del:focus-visible { opacity: 1; }
    .snkr-ai-dr-del:hover, .snkr-ai-dr-del:focus-visible { background: var(--ai-border); color: var(--ai-ink); }
    .snkr-ai-dr-empty { margin: 0; padding: 10px 8px; font-size: 13px; color: var(--ai-muted); }

    .snkr-assistant #snkr-messages { background: #fff; padding: 16px; gap: 0; }
    #snkr-ai-welcome {
      position: relative; display: flex; flex-direction: column; align-items: center; text-align: center;
      padding: 28px 16px 16px; overflow-y: auto; flex: 1;
    }
    #snkr-ai-welcome[hidden] { display: none; }
    .snkr-ai-hero { position: relative; width: 64px; height: 64px; }
    .snkr-ai-hero::before {
      content: ""; position: absolute; left: 50%; top: 50%; width: 260px; height: 180px; pointer-events: none;
      transform: translate(-50%, -55%);
      background: radial-gradient(closest-side, rgba(240,86,154,0.14), transparent) 60% 40% / 220px 160px no-repeat,
                  radial-gradient(closest-side, rgba(46,168,255,0.16), transparent) 30% 60% / 200px 150px no-repeat;
    }
    .snkr-ai-hero svg { position: relative; width: 64px; height: 64px; filter: drop-shadow(0 6px 14px rgba(109,107,246,0.28)); }
    .snkr-ai-greet {
      margin: 14px 0 0; font-size: 24px; font-weight: 600; line-height: 32px; color: var(--ai-ink);
      background: var(--snkr-ai-grad); -webkit-background-clip: text; background-clip: text; -webkit-text-fill-color: transparent;
    }
    .snkr-ai-sub { margin: 6px 0 0; max-width: 420px; font-size: 14px; line-height: 20px; color: var(--ai-muted); text-wrap: balance; }
    /* topics: chips under the greeting, then a "+" listing every topic, where each can be kept as a chip */
    .snkr-ai-topics { position: relative; display: flex; flex-wrap: wrap; justify-content: center; gap: 6px; width: 100%; margin-top: 16px; }
    .snkr-ai-topics:empty { display: none; }
    .snkr-ai-more {
      display: inline-flex; align-items: center; justify-content: center; width: 30px; height: 30px; padding: 0;
      color: #535862; background: #fff; border: 1px solid var(--ai-border); border-radius: 999px; cursor: pointer; outline: none;
      transition: background-color 0.12s ease, border-color 0.12s ease;
    }
    .snkr-ai-more svg { transition: transform 0.18s ease; }
    .snkr-ai-more:hover, .snkr-ai-more:focus-visible { background: var(--ai-hover); border-color: var(--ai-border-strong); }
    .snkr-ai-more[aria-expanded="true"] { background: #F5F5F5; border-color: var(--ai-border-strong); }
    .snkr-ai-more[aria-expanded="true"] svg { transform: rotate(45deg); }
    .snkr-ai-menu {
      position: absolute; top: 100%; left: 50%; z-index: 5; width: 270px; max-width: 100%; margin-top: 8px; padding: 8px;
      text-align: left; background: #fff; border: 1px solid var(--ai-border); border-radius: 14px;
      box-shadow: 0 12px 28px -6px rgba(10,13,18,0.16), 0 4px 8px -4px rgba(10,13,18,0.06);
      transform: translateX(-50%); transform-origin: top; animation: snkr-ai-menu-in 0.2s cubic-bezier(0.2,0.9,0.3,1.2);
    }
    .snkr-ai-menu[hidden] { display: none; }
    @keyframes snkr-ai-menu-in { from { opacity: 0; transform: translate(-50%, -6px) scale(0.96); } }
    .snkr-ai-menu-head { display: flex; justify-content: space-between; padding: 4px 8px 6px; font-size: 12px; font-weight: 500; color: var(--ai-muted); }
    .snkr-ai-menu ul { list-style: none; margin: 0; padding: 0; }
    .snkr-ai-menu li { display: flex; align-items: center; gap: 4px; }
    .snkr-ai-menu-pick {
      flex: 1; min-width: 0; display: flex; align-items: center; gap: 10px; height: 36px; padding: 0 8px;
      font: inherit; font-size: 14px; font-weight: 500; color: var(--ai-ink); text-align: left;
      background: transparent; border: 0; border-radius: 8px; cursor: pointer; outline: none;
    }
    .snkr-ai-menu-pick.is-active { font-weight: 600; background: #F5F5F5; }
    .snkr-ai-menu-pick:hover, .snkr-ai-menu-pick:focus-visible, .snkr-ai-menu-pin:hover, .snkr-ai-menu-pin:focus-visible { background: #F5F5F5; }
    .snkr-ai-menu-pick .snkr-ai-ic svg { width: 16px; height: 16px; }
    .snkr-ai-menu-pick.is-active .snkr-ai-ic { color: var(--ai-ink); }
    .snkr-ai-menu-label { overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
    .snkr-ai-menu-count { flex: none; margin-left: auto; font-size: 12px; font-weight: 400; color: var(--ai-muted); }
    .snkr-ai-menu-pin {
      flex: none; display: inline-flex; align-items: center; justify-content: center; width: 36px; height: 36px;
      background: transparent; border: 0; border-radius: 8px; cursor: pointer; outline: none;
    }
    .snkr-ai-menu-pin span {
      display: inline-flex; align-items: center; justify-content: center; width: 18px; height: 18px; color: #fff;
      background: #fff; border: 1px solid var(--ai-border-strong); border-radius: 5px; transition: background-color 0.12s ease;
    }
    .snkr-ai-menu-pin[aria-pressed="true"] span { background: var(--ai-ink); border-color: var(--ai-ink); }
    .snkr-ai-starters { display: flex; flex-direction: column; gap: 6px; width: 100%; margin-top: 20px; }
    .snkr-ai-starter {
      display: flex; align-items: center; gap: 10px; width: 100%; min-height: 44px; padding: 8px 10px 8px 12px;
      font: inherit; font-size: 14px; font-weight: 500; color: var(--ai-ink); text-align: left;
      background: #fff; border: 1px solid var(--ai-border); border-radius: 10px; cursor: pointer; outline: none;
      transition: background-color 0.12s ease, border-color 0.12s ease;
    }
    .snkr-ai-starter:hover, .snkr-ai-starter:focus-visible { background: var(--ai-hover); border-color: var(--ai-border-strong); }
    .snkr-ai-starter-label { flex: 1; min-width: 0; text-align: left; line-height: 20px; }
    .snkr-ai-ic { display: inline-flex; flex: none; color: var(--ai-muted); }
    .snkr-ai-ic svg { width: 18px; height: 18px; }
    .snkr-ai-chev { display: inline-flex; flex: none; color: var(--ai-muted); transition: transform 0.12s ease; }
    .snkr-ai-starter:hover .snkr-ai-chev { transform: translateX(2px); }

    /* conversation */
    .snkr-assistant .snkr-row { margin-bottom: 14px; }
    .snkr-assistant .snkr-row-inner { align-items: flex-start; max-width: 92%; }
    .snkr-assistant .snkr-row.agent .snkr-row-inner { max-width: 100%; }
    .snkr-assistant .snkr-user-avatar { display: none; }
    .snkr-assistant .snkr-agent-avatar { width: 28px; height: 28px; background: none; margin-top: 6px; }
    .snkr-assistant .snkr-agent-avatar svg { width: 28px; height: 28px; }
    .snkr-assistant .snkr-row-inner:has(.snkr-bubble.streaming) .snkr-agent-avatar svg,
    .snkr-assistant .snkr-row-inner:has(#snkr-typing) .snkr-agent-avatar svg { animation: snkr-ai-turn 1.6s linear infinite; }
    @keyframes snkr-ai-turn { to { transform: rotate(360deg); } }
    .snkr-assistant .snkr-row.user .snkr-bubble {
      background: var(--ai-ink); color: #fff; font-size: 14px; line-height: 20px;
      padding: 10px 12px; border-radius: 12px 4px 12px 12px;
    }
    /* the page a question was asked about, above it */
    .snkr-ai-uctx { display: flex; align-items: center; gap: 4px; margin-bottom: 2px; font-size: 11px; font-weight: 500; line-height: 16px; color: rgba(255,255,255,0.7); }
    .snkr-ai-uctx svg { flex: none; }
    /* tables: a card with quiet headers, figures on the right and the row count below */
    /* a wide table scrolls inside the answer rather than widening it */
    .snkr-assistant .snkr-row.agent .snkr-row-inner > .snkr-bubble, .snkr-assistant .snkr-ai-col > .snkr-bubble { min-width: 0; }
    .snkr-assistant .snkr-row.agent .snkr-bubble .snkr-table-wrap {
      max-width: 100%; margin: 12px 0 0; overflow-x: auto; background: #fff; border: 1px solid var(--ai-border); border-radius: 10px;
    }
    .snkr-assistant .snkr-table-wrap table { width: 100%; border-collapse: collapse; font-size: 13px; line-height: 18px; text-align: left; }
    .snkr-assistant .snkr-table-wrap th {
      padding: 6px 12px; font-size: 11px; font-weight: 500; letter-spacing: 0.04em; text-transform: uppercase;
      color: var(--ai-muted); background: #FAFAFA; border: 0;
    }
    .snkr-assistant .snkr-table-wrap td { padding: 8px 12px; color: #535862; white-space: nowrap; border: 0; border-top: 1px solid var(--ai-border); background: none; }
    .snkr-assistant .snkr-table-wrap td.snkr-tb-first { font-weight: 500; color: var(--ai-ink); white-space: normal; }
    .snkr-assistant .snkr-table-wrap tr:nth-child(even) td { background: none; }
    .snkr-assistant .snkr-table-wrap .snkr-tb-right { text-align: right; font-variant-numeric: tabular-nums; }
    .snkr-assistant .snkr-table-wrap td.snkr-tb-neg { font-weight: 600; color: #D92D20; }
    .snkr-assistant .snkr-row.agent .snkr-bubble .snkr-table-wrap td code {
      margin-left: 4px; padding: 0 6px; font-size: 11px; font-weight: 500; line-height: 16px; white-space: nowrap;
      color: #DC6803; background: #FFFAEB; border: 0; border-radius: 6px;
    }
    .snkr-assistant .snkr-row.agent .snkr-bubble .snkr-table-wrap td code:first-child { margin-left: 0; }
    .snkr-tb-sub { display: block; font-size: 12px; font-weight: 400; color: var(--ai-muted); white-space: normal; }
    .snkr-tb-bar { display: block; width: 64px; height: 4px; margin: 4px 0 0 auto; overflow: hidden; border-radius: 999px; background: var(--ai-border, #E9EAEB); }
    .snkr-tb-bar i { display: block; height: 100%; border-radius: inherit; background: var(--snkr-ai-2, #6D6BF6); }
    .snkr-tb-person { display: flex; align-items: center; gap: 10px; }
    .snkr-tb-av {
      flex: none; display: inline-flex; align-items: center; justify-content: center; width: 28px; height: 28px;
      font-size: 11px; font-weight: 600; color: #535862; background: #F0F0EE; border-radius: 50%;
    }
    .snkr-tb-foot { display: none; }
    .snkr-assistant .snkr-tb-foot:not(:empty) {
      display: block; padding: 6px 12px; font-size: 12px; color: var(--ai-muted); background: #FAFAFA; border-top: 1px solid var(--ai-border);
    }
    .snkr-assistant .snkr-row.agent .snkr-bubble {
      position: relative; background: transparent; color: var(--ai-body);
      padding: 12px 16px 16px; border-radius: 16px; line-height: 22px; font-size: 14px;
    }
    .snkr-assistant .snkr-row.agent .snkr-bubble > * { position: relative; z-index: 1; }
    .snkr-assistant .snkr-bubble.snkr-ai-done::before {
      content: ""; position: absolute; inset: 0; border-radius: inherit; pointer-events: none;
      background: linear-gradient(135deg, #f3f9ff 0%, #f8f6ff 40%, #fff5fa 78%, #fff8f1 100%);
    }
    .snkr-assistant .snkr-bubble.snkr-ai-arrive::before { animation: snkr-ai-fade 0.6s ease both; }
    .snkr-assistant .snkr-bubble.snkr-ai-arrive::after {
      content: ""; position: absolute; inset: 0; border-radius: inherit; pointer-events: none;
      background: linear-gradient(105deg, transparent 35%, rgba(109,107,246,0.14) 45%, rgba(240,86,154,0.16) 52%, rgba(255,154,77,0.12) 58%, transparent 68%) no-repeat;
      background-size: 300% 100%; animation: snkr-ai-shimmer 1.3s ease-out 0.15s both;
    }
    @keyframes snkr-ai-fade { from { opacity: 0; } to { opacity: 1; } }
    @keyframes snkr-ai-shimmer { from { background-position: 100% 0; } to { background-position: 0 0; opacity: 0; } }
    .snkr-assistant .snkr-bubble.streaming::after { display: none; }
    .snkr-assistant .snkr-row.agent .snkr-bubble strong { color: var(--ai-ink); }
    .snkr-assistant .snkr-row.agent .snkr-bubble code {
      font-family: inherit; font-size: 13px; font-weight: 500; color: var(--ai-ink); white-space: nowrap;
      background: #fff; border: 1px solid #E4E2F7; border-radius: 6px; padding: 1px 6px;
    }
    .snkr-assistant .snkr-row.agent .snkr-bubble pre code { white-space: pre; border: 0; background: none; padding: 0; color: inherit; }
    .snkr-assistant .snkr-row.agent .snkr-bubble a { color: var(--ai-link); border-bottom: 0; }
    /* steps: numbered badges down the left */
    .snkr-assistant .snkr-row.agent .snkr-bubble ol { list-style: none; margin: 14px 0 0; padding: 0; counter-reset: snkr-step; }
    .snkr-assistant .snkr-row.agent .snkr-bubble ol > li { position: relative; padding-left: 30px; counter-increment: snkr-step; margin: 0; }
    .snkr-assistant .snkr-row.agent .snkr-bubble ol > li + li { margin-top: 12px; }
    .snkr-assistant .snkr-row.agent .snkr-bubble ol > li::before {
      content: counter(snkr-step); position: absolute; left: 0; top: 1px; width: 20px; height: 20px;
      font-size: 11px; font-weight: 600; line-height: 20px; text-align: center;
      color: var(--ai-step-fg); background: var(--ai-step-bg); border-radius: 999px;
    }
    .snkr-assistant #snkr-typing { margin-top: 10px; }
    .snkr-assistant .snkr-row-inner:has(.snkr-ai-steps) #snkr-typing { display: none; }
    .snkr-ai-steps { display: flex; flex-direction: column; gap: 6px; padding: 10px 4px 4px; font-size: 13px; line-height: 18px; color: var(--ai-muted); }
    .snkr-ai-col { flex: 1; min-width: 0; display: flex; flex-direction: column; }
    .snkr-ai-col > .snkr-ai-steps { padding: 6px 4px 8px; }
    .snkr-ai-steps.finished:has(.snkr-ai-steps-toggle):not(.open) .snkr-ai-step { display: none; }
    .snkr-ai-steps-toggle {
      display: inline-flex; align-items: center; gap: 8px; align-self: flex-start; padding: 0; border: 0; background: none;
      font: inherit; color: var(--ai-muted); cursor: pointer;
    }
    .snkr-ai-steps-toggle:hover, .snkr-ai-steps-toggle:focus-visible { color: var(--ai-ink); }
    .snkr-ai-steps-toggle::after {
      content: ""; width: 6px; height: 6px; margin-left: 2px; border: solid currentColor; border-width: 0 1.5px 1.5px 0;
      transform: translateY(-2px) rotate(45deg); transition: transform 0.15s ease;
    }
    .snkr-ai-steps.open .snkr-ai-steps-toggle::after { transform: translateY(1px) rotate(-135deg); }
    .snkr-ai-steps-toggle i, .snkr-ai-step.done i {
      width: 12px; height: 12px; flex: none; border: 0; border-radius: 0; animation: none; background: var(--ai-step-fg);
      -webkit-mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 12 12'%3E%3Cpath d='M2.5 6.2l2.2 2.2 4.8-4.8' fill='none' stroke='black' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E") center / 12px no-repeat;
      mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 12 12'%3E%3Cpath d='M2.5 6.2l2.2 2.2 4.8-4.8' fill='none' stroke='black' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E") center / 12px no-repeat;
    }
    .snkr-ai-step { display: flex; align-items: center; gap: 8px; }
    .snkr-ai-step i {
      width: 12px; height: 12px; flex: none; border-radius: 50%;
      border: 2px solid var(--ai-border); border-top-color: var(--snkr-ai-2); animation: snkr-ai-turn 0.8s linear infinite;
    }
    .snkr-ai-step.failed i { border: 0; animation: none; background: #F04438; border-radius: 50%; }
    .snkr-ai-step.failed span { color: #B42318; }
    /* the card for a change the agent wants to make */
    .snkr-ai-plan-group { display: flex; flex-direction: column; gap: 8px; margin-top: 14px; }
    .snkr-ai-plan-group > .snkr-ai-plan { margin-top: 0; }
    .snkr-ai-plan, .snkr-ai-draft { padding: 12px; background: #fff; border: 1px solid var(--ai-border); border-radius: 10px; }
    .snkr-ai-plan { margin-top: 14px; }
    .snkr-ai-plan-head { display: flex; align-items: center; gap: 8px; font-size: 14px; line-height: 20px; color: var(--ai-ink); }
    .snkr-ai-plan-head strong { font-weight: 600; }
    .snkr-ai-plan-icon { display: inline-flex; color: #DC6803; }
    .snkr-ai-plan-icon svg { width: 16px; height: 16px; }
    .snkr-ai-plan-quote {
      margin: 8px 0 0; padding: 6px 10px; font-size: 13px; line-height: 18px; color: #414651; white-space: pre-wrap; overflow-wrap: anywhere;
      background: #FAFAFA; border-left: 3px solid var(--snkr-ai-2); border-radius: 8px;
    }
    .snkr-ai-plan-quote:empty { display: none; }
    .snkr-ai-plan-bar { height: 6px; margin: 12px 0 0; border-radius: 999px; background: var(--ai-border); overflow: hidden; }
    .snkr-ai-plan-bar[hidden] { display: none; }
    .snkr-ai-plan-bar i {
      display: block; height: 100%; border-radius: inherit; background: var(--snkr-ai-2);
      transform: scaleX(0); transform-origin: left; transition: transform 0.5s ease;
    }
    .snkr-ai-plan-steps { list-style: none; margin: 8px 0 0; padding: 0; }
    .snkr-ai-plan-step { display: flex; align-items: flex-start; gap: 8px; padding: 2px 0; font-size: 13px; line-height: 20px; color: #414651; }
    .snkr-ai-plan-mark { flex: none; display: inline-flex; align-items: center; justify-content: center; width: 4px; height: 20px; }
    .snkr-ai-plan-mark::before { content: ""; width: 4px; height: 4px; border-radius: 50%; background: var(--ai-subtle); }
    .snkr-ai-plan-text { flex: 1; min-width: 0; }
    .snkr-ai-plan-state { flex: none; font-size: 12px; white-space: nowrap; color: var(--ai-muted); }
    /* confirmed: the lines become a checklist, ticked off as the work is done */
    .snkr-ai-plan.is-confirmed .snkr-ai-plan-step { padding: 4px 0; color: var(--ai-subtle); }
    .snkr-ai-plan.is-confirmed .snkr-ai-plan-mark { width: 20px; height: 20px; border: 1px solid var(--ai-border-strong); border-radius: 50%; box-sizing: border-box; }
    .snkr-ai-plan.is-confirmed .snkr-ai-plan-mark::before { display: none; }
    .snkr-ai-plan.is-confirmed .snkr-ai-plan-step.running { font-weight: 500; color: var(--ai-ink); }
    .snkr-ai-plan.is-confirmed .snkr-ai-plan-step.running .snkr-ai-plan-mark { border: 0; background: var(--ai-chip-bg); }
    .snkr-ai-plan.is-confirmed .snkr-ai-plan-step.running .snkr-ai-plan-mark::before {
      display: block; width: 10px; height: 10px; background: none; border: 2px solid var(--ai-step-bg); border-top-color: var(--ai-ink);
      animation: snkr-ai-turn 0.8s linear infinite;
    }
    .snkr-ai-plan-step.running .snkr-ai-plan-state { font-weight: 500; color: var(--ai-ink); }
    .snkr-ai-plan.is-confirmed .snkr-ai-plan-step.done { color: #414651; }
    .snkr-ai-plan.is-confirmed .snkr-ai-plan-step.done .snkr-ai-plan-mark { border: 0; background: #ECFDF3; color: #079455; }
    .snkr-ai-plan-mark svg { width: 12px; height: 12px; }
    .snkr-ai-plan.is-confirmed .snkr-ai-plan-step.failed { color: #B42318; }
    .snkr-ai-plan.is-confirmed .snkr-ai-plan-step.failed .snkr-ai-plan-mark { border: 0; background: #FEF3F2; }
    .snkr-ai-plan-step.failed .snkr-ai-plan-state { color: #B42318; }
    .snkr-ai-plan-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
    .snkr-ai-plan-actions button {
      height: 36px; padding: 0 14px; font: inherit; font-size: 14px; font-weight: 600; border-radius: 8px; cursor: pointer;
      transition: background-color 0.12s ease, filter 0.12s ease, opacity 0.12s ease;
    }
    .snkr-ai-plan-actions button:disabled { opacity: 0.5; cursor: not-allowed; }
    .snkr-ai-plan-yes { color: #fff; background: var(--ai-ink); border: 1px solid var(--ai-ink); }
    .snkr-ai-plan-yes:not(:disabled):hover, .snkr-ai-plan-yes:focus-visible { filter: brightness(1.25); }
    .snkr-ai-plan-no { color: var(--ai-ink); background: #fff; border: 1px solid var(--ai-border-strong); }
    .snkr-ai-plan-no:hover, .snkr-ai-plan-no:focus-visible { background: var(--ai-hover); }
    .snkr-ai-plan-foot {
      display: flex; align-items: center; gap: 6px; margin-top: 12px; padding-top: 10px; border-top: 1px solid var(--ai-border);
      font-size: 13px; font-weight: 500; color: var(--ai-muted);
    }
    .snkr-ai-plan-foot[hidden] { display: none; }
    .snkr-ai-plan.is-confirmed .snkr-ai-plan-foot { color: var(--ai-ink); }
    .snkr-ai-plan.is-finished .snkr-ai-plan-foot { color: #079455; }
    .snkr-ai-plan.is-cancelled .snkr-ai-plan-step { color: var(--ai-subtle); }
    /* a message the agent drafted, which the user can rewrite before it goes */
    .snkr-ai-draft-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; font-size: 12px; font-weight: 500; color: var(--ai-muted); }
    .snkr-ai-draft-head > span:first-child { display: inline-flex; align-items: center; gap: 6px; }
    .snkr-ai-draft-count { font-variant-numeric: tabular-nums; }
    .snkr-ai-draft-count.is-over { color: #D92D20; }
    .snkr-ai-draft-text {
      display: block; box-sizing: border-box; width: 100%; margin-top: 8px; padding: 8px; resize: none;
      font: inherit; font-size: 14px; line-height: 20px; color: var(--ai-ink);
      background: #FAFAFA; border: 1px solid var(--ai-border); border-radius: 8px; outline: none; transition: border-color 0.12s ease, background-color 0.12s ease;
    }
    .snkr-ai-draft-text:focus { background: #fff; border-color: var(--snkr-ai-2); }
    .snkr-ai-draft-sent { margin: 8px 0 0; font-size: 14px; line-height: 20px; color: var(--ai-ink); white-space: pre-wrap; overflow-wrap: anywhere; }
    .snkr-ai-draft-hint { margin: 6px 0 0; font-size: 12px; color: var(--ai-muted); }
    .snkr-ai-draft-hint:empty { display: none; }
    .snkr-ai-step.done i {
      border: 0; animation: none; background: var(--ai-step-bg);
      -webkit-mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 12 12'%3E%3Cpath d='M2.5 6.2l2.2 2.2 4.8-4.8' fill='none' stroke='black' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E") center / 12px no-repeat;
      mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 12 12'%3E%3Cpath d='M2.5 6.2l2.2 2.2 4.8-4.8' fill='none' stroke='black' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E") center / 12px no-repeat;
      background: var(--ai-step-fg);
    }
    .snkr-ai-step:not(.done) span {
      color: var(--ai-body);
      background: linear-gradient(90deg, var(--ai-body) 0%, var(--ai-body) 40%, var(--snkr-ai-2) 50%, var(--ai-body) 60%, var(--ai-body) 100%);
      background-size: 250% 100%; -webkit-background-clip: text; background-clip: text; -webkit-text-fill-color: transparent;
      animation: snkr-ai-shimmer-text 1.6s linear infinite;
    }
    @keyframes snkr-ai-shimmer-text { from { background-position: 100% 0; } to { background-position: 0 0; } }
    .snkr-assistant #snkr-typing span { background: var(--ai-subtle); }
    .snkr-ai-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 18px; }
    .snkr-ai-actions a.snkr-ai-action {
      display: inline-flex; align-items: center; gap: 4px; height: 36px; padding: 0 10px 0 14px;
      font-size: 14px; font-weight: 600; color: var(--ai-ink); text-decoration: none;
      background: #fff; border: 1px solid var(--ai-border-strong); border-radius: 10px;
      box-shadow: 0 1px 2px rgba(10,13,18,0.05); transition: background-color 0.12s ease;
    }
    .snkr-ai-actions a.snkr-ai-action:hover, .snkr-ai-actions a.snkr-ai-action:focus-visible { background: var(--ai-hover); text-decoration: none; }
    .snkr-ai-qs { display: flex; flex-direction: column; gap: 4px; margin-top: 14px; }
    .snkr-ai-q {
      padding: 6px 10px; font: inherit; font-size: 13px; font-weight: 500; text-align: left; color: var(--ai-link);
      background: #fff; border: 1px solid var(--ai-border); border-radius: 8px; cursor: pointer; outline: none;
    }
    .snkr-ai-q:hover, .snkr-ai-q:focus-visible { background: #F3F6FD; }
    .snkr-ai-arrive .snkr-ai-actions, .snkr-ai-arrive .snkr-ai-qs { animation: snkr-ai-pop 0.36s cubic-bezier(0.2,0.9,0.3,1.3) 0.2s both; }
    @keyframes snkr-ai-pop { from { opacity: 0; transform: translateY(8px) scale(0.94); } to { opacity: 1; transform: none; } }

    /* footer: categories, composer, disclaimer */
    .snkr-assistant #snkr-footer { padding: 10px 16px 12px; border-top-color: var(--ai-border); }
    /* the page the question is about: follows the page you are on, and can be taken off */
    #snkr-ai-ctx:empty { display: none; }
    .snkr-ai-ctx {
      display: flex; align-items: center; gap: 6px; margin-bottom: 6px; padding: 4px 4px 4px 10px;
      font-size: 13px; line-height: 18px; color: #535862; background: #F5F5F5; border-radius: 10px;
    }
    .snkr-ai-ctx > svg { flex: none; color: var(--ai-muted); }
    .snkr-ai-ctx-pill {
      display: inline-flex; align-items: center; gap: 6px; min-width: 0; padding: 2px 8px 2px 6px; font-weight: 500;
      color: var(--ai-ink); background: #fff; border: 1px solid #D9D6FE; border-radius: 6px;
    }
    .snkr-ai-ctx-pill span, .snkr-ai-ctx-add span { overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
    .snkr-ai-ctx-pill .snkr-ai-ic svg { width: 14px; height: 14px; }
    .snkr-ai-ctx-x {
      flex: none; display: inline-flex; align-items: center; justify-content: center; width: 26px; height: 26px; margin-left: auto; padding: 0;
      color: var(--ai-muted); background: transparent; border: 0; border-radius: 6px; cursor: pointer;
    }
    .snkr-ai-ctx-x:hover, .snkr-ai-ctx-x:focus-visible { color: var(--ai-ink); background: var(--ai-border); }
    .snkr-ai-ctx-add {
      display: flex; align-items: center; gap: 6px; max-width: 100%; height: 34px; margin-bottom: 6px; padding: 0 10px;
      font: inherit; font-size: 13px; font-weight: 500; color: var(--ai-muted); background: transparent;
      border: 1px dashed var(--ai-border-strong); border-radius: 10px; cursor: pointer;
    }
    .snkr-ai-ctx-add:hover, .snkr-ai-ctx-add:focus-visible { color: var(--ai-ink); background: var(--ai-hover); border-color: #A4A7AE; }
    .snkr-ai-ctx-add svg { flex: none; }
    .snkr-assistant .snkr-ctx-bar { display: none !important; }
    .snkr-ai-cat {
      display: inline-flex; align-items: center; gap: 6px; height: 30px; padding: 0 12px 0 10px;
      font: inherit; font-size: 13px; font-weight: 500; color: var(--ai-body); cursor: pointer; outline: none;
      background: #fff; border: 1px solid var(--ai-border); border-radius: 999px;
      transition: background-color 0.12s ease, border-color 0.12s ease;
    }
    .snkr-ai-cat .snkr-ai-ic svg { width: 15px; height: 15px; }
    .snkr-ai-cat:hover, .snkr-ai-cat:focus-visible { background: var(--ai-hover); border-color: var(--ai-border-strong); }
    .snkr-ai-cat.is-active {
      color: var(--ai-ink); border-color: transparent;
      background: linear-gradient(#fff, #fff) padding-box, var(--snkr-ai-grad) border-box;
    }
    .snkr-ai-cat.is-active .snkr-ai-ic { color: var(--snkr-ai-2); }
    .snkr-assistant #snkr-input-box {
      border: 1px solid var(--ai-border-strong); border-radius: 12px;
      box-shadow: 0 1px 2px rgba(10,13,18,0.05); overflow: visible;
    }
    .snkr-assistant #snkr-input-box:focus-within {
      border-color: transparent;
      background: linear-gradient(#fff, #fff) padding-box, var(--snkr-ai-grad) border-box;
      box-shadow: 0 0 0 4px rgba(109,107,246,0.14), 0 6px 16px -8px rgba(196,79,224,0.5);
    }
    .snkr-assistant #snkr-input { padding: 10px 12px 4px; font-size: 14px; color: var(--ai-ink); }
    .snkr-assistant #snkr-input::placeholder { color: var(--ai-muted); }
    .snkr-assistant #snkr-footer-row { justify-content: flex-end; padding: 2px 8px 8px; }
    .snkr-assistant #snkr-send { width: 32px; height: 32px; background: var(--ai-border-strong); box-shadow: none; }
    .snkr-assistant #snkr-send.snkr-send-active { background: var(--snkr-ai-grad); box-shadow: none; }
    .snkr-assistant #snkr-send.snkr-send-active:hover { transform: none; filter: brightness(1.08); }
    #snkr-ai-foot { position: relative; display: flex; align-items: center; gap: 12px; margin-top: 8px; }
    #snkr-ai-disclaimer { flex: 1 1 auto; min-width: 0; margin: 0; font-size: 11px; line-height: 16px; color: var(--ai-subtle); text-align: center; }
    #snkr-ai-disclaimer:empty { display: none; }
    /* how much of the plan is used, for a user the host lets see it: a ring, and the details above it on a press */
    .snkr-ai-usage { flex: none; }
    .snkr-ai-usage[hidden] { display: none; }
    .snkr-ai-usage:not([hidden]) + #snkr-ai-disclaimer { text-align: right; }
    .snkr-ai-usage-btn {
      display: inline-flex; align-items: center; gap: 9px; height: 24px; margin-left: 4px; padding: 0 6px;
      font: inherit; font-size: 13px; line-height: 18px; color: var(--ai-body); white-space: nowrap;
      background: transparent; border: 0; border-radius: 6px; cursor: pointer;
    }
    .snkr-ai-usage-btn:hover, .snkr-ai-usage-btn[aria-expanded="true"] { color: var(--ai-ink); background: var(--ai-hover); }
    .snkr-ai-ring { flex: none; transform: rotate(-90deg); }
    .snkr-ai-ring circle { fill: none; stroke-width: 2; }
    .snkr-ai-ring .snkr-ai-ring-track { stroke: var(--ai-border-strong); }
    .snkr-ai-ring .snkr-ai-ring-fill { stroke: #6BBFCE; stroke-linecap: round; }
    .snkr-ai-usage.is-out .snkr-ai-ring-fill { stroke: #C82A1D; }
    .snkr-ai-usage-pop {
      position: absolute; left: -11px; bottom: calc(100% + 11px); z-index: 5; box-sizing: border-box;
      width: 404px; max-width: calc(100% + 22px); padding: 20px 16px 18px;
      background: #fff; border: 1px solid var(--ai-border); border-radius: 16px;
      box-shadow: 0 12px 32px -8px rgba(10,13,18,0.18), 0 2px 6px rgba(10,13,18,0.06);
    }
    .snkr-ai-usage-pop[hidden] { display: none; }
    .snkr-ai-usage-pop::after {
      content: ""; position: absolute; left: 24px; bottom: -6px; width: 10px; height: 10px; background: #fff;
      border-right: 1px solid var(--ai-border); border-bottom: 1px solid var(--ai-border); transform: rotate(45deg);
    }
    .snkr-ai-usage-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; min-height: 32px; }
    .snkr-ai-usage-head strong { font-size: 14px; line-height: 20px; font-weight: 600; color: var(--ai-ink); }
    .snkr-ai-upgrade {
      flex: none; display: inline-flex; align-items: center; gap: 4px; height: 32px; padding: 0 6px 0 10px;
      font: inherit; font-size: 14px; line-height: 20px; font-weight: 600; color: #fff;
      background: #2B303B; border: 0; border-radius: 8px; cursor: pointer;
    }
    .snkr-ai-upgrade:hover, .snkr-ai-upgrade:focus-visible { background: #181D27; }
    .snkr-ai-upgrade[hidden] { display: none; }
    .snkr-ai-usage-pct { margin-top: 18px; font-size: 20px; line-height: 28px; font-weight: 700; color: var(--ai-ink); }
    .snkr-ai-usage-left { margin-top: 8px; font-size: 13px; line-height: 18px; color: var(--ai-body); }
    .snkr-ai-usage-bar { height: 8px; margin-top: 16px; overflow: hidden; background: #E9ECEF; border-radius: 999px; }
    .snkr-ai-usage-bar i { display: block; height: 100%; background: #6BBFCE; border-radius: inherit; }
    .snkr-ai-usage.is-out .snkr-ai-usage-bar i { background: #C82A1D; }
    .snkr-ai-usage-renew { display: flex; justify-content: space-between; gap: 12px; margin-top: 17px; font-size: 13px; line-height: 18px; color: var(--ai-muted); }
    .snkr-ai-usage-renew[hidden] { display: none; }
    .snkr-ai-usage-renew strong { font-weight: 600; color: var(--ai-ink); }
    /* the message in the conversation when the plan is used up */
    .snkr-ai-out { padding: 11px 0 8px; }
    .snkr-ai-out strong { display: block; font-size: 15px; line-height: 22px; font-weight: 600; color: var(--ai-ink); }
    .snkr-ai-out p { margin: 6px 0 0; color: var(--ai-muted); }
    .snkr-ai-out .snkr-ai-upgrade { margin-top: 15px; }
    .snkr-assistant #snkr-branding { padding-bottom: 8px; }
    .snkr-assistant button:focus-visible, .snkr-assistant a:focus-visible { outline: 2px solid var(--snkr-ai-2); outline-offset: 2px; }
    @media (prefers-reduced-motion: reduce) {
      .snkr-assistant .snkr-agent-avatar svg, .snkr-assistant .snkr-bubble.snkr-ai-arrive::before,
      .snkr-ai-arrive .snkr-ai-actions, .snkr-ai-arrive .snkr-ai-qs,
      .snkr-ai-step i, .snkr-ai-step span, .snkr-ai-plan-step.running .snkr-ai-plan-mark::before { animation: none !important; }
      .snkr-ai-plan-bar i { transition: none; }
      .snkr-assistant .snkr-bubble.snkr-ai-arrive::after { display: none; }
    }

    /* ── While the settings load: a plain panel, neither layout yet ── */
    #snkr-boot { display: none; }
    :host(.snkr-pending) #snkr-panel { background: #fff; }
    :host(.snkr-pending) #snkr-home, :host(.snkr-pending) #snkr-chat, :host(.snkr-pending) #snkr-hist-overlay { display: none !important; }
    :host(.snkr-pending) #snkr-toggle, :host(.snkr-pending) #snkr-probe { visibility: hidden; }
    :host(.snkr-pending) #snkr-boot { display: flex; flex: 1; align-items: center; justify-content: center; gap: 6px; }
    #snkr-boot span { width: 7px; height: 7px; border-radius: 50%; background: #CBD5E1; animation: snkr-boot 1s ease-in-out infinite; }
    #snkr-boot span:nth-child(2) { animation-delay: 0.15s; }
    #snkr-boot span:nth-child(3) { animation-delay: 0.3s; }
    @keyframes snkr-boot { 0%, 80%, 100% { opacity: 0.35; } 40% { opacity: 1; } }
    @media (prefers-reduced-motion: reduce) { #snkr-boot span { animation: none; } }

    /* ── Mobile ──────────────────────── */
    @media (max-width: 480px) {
      #snkr-panel { width: calc(100vw - 16px); height: calc(100dvh - 100px); right: 8px; bottom: 88px; border-radius: 16px; }
      #snkr-panel.snkr-expanded { width: calc(100vw - 16px); height: calc(100dvh - 100px); }
      #snkr-toggle { right: 16px; bottom: 20px; }
      #snkr-probe { right: 8px; max-width: calc(100vw - 88px); }
    }

    /* ── Embedded (init option container): fills the host element ── */
    #snkr-panel.snkr-embedded, #snkr-panel.snkr-embedded.snkr-expanded {
      position: relative; top: auto; right: auto; bottom: auto; left: auto; z-index: auto;
      width: 100%; height: 100%; border: 0; border-radius: 0; box-shadow: none; animation: none;
    }
    .snkr-embedded #snkr-expand-btn { display: none; }
    .snkr-embedded #snkr-ai-drawer { border-radius: 0; }
  `;

  // ─── Icons ────────────────────────────────────────────────────────────────────

  var I = {
    chat:     '<svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>',
    x:        '<svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>',
    xsm:      '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>',
    send:     '<svg width="15" height="15" viewBox="0 0 24 24" fill="none"><line x1="22" y1="2" x2="11" y2="13" stroke="#fff" stroke-width="2.5" stroke-linecap="round"/><polygon points="22 2 15 22 11 13 2 9 22 2" fill="#fff"/></svg>',
    back:     '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 18 9 12 15 6"/></svg>',
    dots:     '<svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor"><circle cx="5" cy="12" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="19" cy="12" r="2"/></svg>',
    expand:   '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"/></svg>',
    compress: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M8 3v5H3M21 8h-5V3M3 16h5v5M16 21v-5h5"/></svg>',
    download: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>',
    arrow:    '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><line x1="5" y1="12" x2="19" y2="12"/><polyline points="12 5 19 12 12 19"/></svg>',
    chevron:  '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg>',
    check:    '<svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>',
    newchat:  '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 013 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>',
    attach:   '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48"/></svg>',
    mic:      '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" y1="19" x2="12" y2="23"/><line x1="8" y1="23" x2="16" y2="23"/></svg>',
    micoff:   '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="1" y1="1" x2="23" y2="23"/><path d="M9 9v3a3 3 0 0 0 5.12 2.12M15 9.34V4a3 3 0 0 0-5.94-.6"/><path d="M17 16.95A7 7 0 0 1 5 12v-2m14 0v2a7 7 0 0 1-.11 1.23"/><line x1="12" y1="19" x2="12" y2="23"/><line x1="8" y1="23" x2="16" y2="23"/></svg>',
    history:  '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 1 0 .49-4.95L1 10"/><polyline points="12 7 12 12 15 15"/></svg>',
    endchat:  '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/></svg>',
    fileicon: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><polyline points="13 2 13 9 20 9"/></svg>',
    shield:   '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>',
    sparkle:  '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><path d="M12 2l2.4 7.4H22l-6.2 4.5 2.4 7.4L12 17l-6.2 4.3 2.4-7.4L2 9.4h7.6z"/></svg>',
    person:   '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><path d="M12 12c2.7 0 4.8-2.1 4.8-4.8S14.7 2.4 12 2.4 7.2 4.5 7.2 7.2 9.3 12 12 12zm0 2.4c-3.2 0-9.6 1.6-9.6 4.8v2.4h19.2v-2.4c0-3.2-6.4-4.8-9.6-4.8z"/></svg>',
  };

  // ─── Page context bar ───────────────────────────────────────────────────────
  // Visible UI for page-context-awareness (setContext/clearContext): a small
  // dismissible chip shown above the chat, so the visitor can see (and expand)
  // what record the host app has attached to the conversation — not just have
  // it silently sent to the agent. One instance is mounted on the home screen
  // and one on the chat screen; _syncContextBar() keeps both in sync.

  function _titleCase(key) {
    return String(key).replace(/[_-]+/g, " ").replace(/\b\w/g, function (c) { return c.toUpperCase(); });
  }

  function _contextLabel(ctx, t) {
    if (!ctx) return "";
    if (typeof ctx.summary === "string" && ctx.summary) return ctx.summary;
    var kind = ctx.type || ctx.entity_type || ctx.page || null;
    return kind ? _titleCase(kind) : t("page_context");
  }

  function _contextRows(ctx) {
    if (!ctx || typeof ctx !== "object") return [];
    // "type"/"entity_type"/"page" already surface as the chip's label — skip
    // whichever one actually supplied it so the expanded detail isn't redundant.
    var kindKey = ctx.type ? "type" : ctx.entity_type ? "entity_type" : ctx.page ? "page" : null;
    var rows = [];
    Object.keys(ctx).forEach(function (key) {
      if (key === "summary" || key === kindKey) return;
      var value = ctx[key];
      if (value === null || value === undefined || value === "") return;
      if (typeof value === "object") return; // keep the chip flat/simple
      rows.push({ label: _titleCase(key), value: String(value) });
    });
    return rows;
  }

  function _buildContextBarEl(t) {
    var root = document.createElement("div");
    root.className = "snkr-ctx-bar";

    var row = document.createElement("div");
    row.className = "snkr-ctx-bar-row";

    var summaryBtn = document.createElement("button");
    summaryBtn.type = "button";
    summaryBtn.className = "snkr-ctx-summary";
    summaryBtn.setAttribute("aria-expanded", "false");

    var icon = document.createElement("span");
    icon.className = "snkr-ctx-icon";
    icon.innerHTML = I.fileicon;

    var label = document.createElement("span");
    label.className = "snkr-ctx-label";

    var chevron = document.createElement("span");
    chevron.className = "snkr-ctx-chevron";
    chevron.innerHTML = I.chevron;

    summaryBtn.appendChild(icon);
    summaryBtn.appendChild(label);
    summaryBtn.appendChild(chevron);

    var closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "snkr-ctx-close";
    closeBtn.setAttribute("aria-label", t("clear_page_context"));
    closeBtn.innerHTML = I.xsm;

    row.appendChild(summaryBtn);
    row.appendChild(closeBtn);

    var detail = document.createElement("div");
    detail.className = "snkr-ctx-detail";

    root.appendChild(row);
    root.appendChild(detail);

    return { root: root, summaryBtn: summaryBtn, label: label, closeBtn: closeBtn, detail: detail };
  }

  // ─── Widget ───────────────────────────────────────────────────────────────────

  // The host app's pages the user can open: [{ path: "/fleets", title, description }]. The assistant
  // layout's answers link to them, and only links to these paths become buttons.
  var PAGE_PATH = /^\/(?!\/)[^\s<>()\[\]`]{0,199}$/;
  // A page of one record names the record's id as a whole path segment: /trips/{id}
  var PAGE_PLACEHOLDER = /^\{[a-z][a-z0-9_]{0,30}\}$/;
  var PAGE_RECORD_ID = /^[A-Za-z0-9_-]{1,64}$/;

  function isPagePath(path) {
    if (typeof path !== "string" || !PAGE_PATH.test(path)) return false;
    var cut = path.indexOf("?");
    if (cut >= 0 && path.slice(cut).indexOf("{") >= 0) return false;
    return (cut >= 0 ? path.slice(0, cut) : path).split("/").every(function (part) {
      return (part.indexOf("{") < 0 && part.indexOf("}") < 0) || PAGE_PLACEHOLDER.test(part);
    });
  }

  // Whether an in-app link (query and fragment aside) is one of the host's pages, or one record's page
  function isKnownPage(pages, href) {
    var path = String(href).split(/[?#]/)[0];
    var parts = path.split("/");
    return pages.some(function (p) {
      if (p.path === path) return true;
      if (p.path.indexOf("{") < 0) return false;
      var want = p.path.split("/");
      return want.length === parts.length && want.every(function (part, i) {
        return PAGE_PLACEHOLDER.test(part) ? PAGE_RECORD_ID.test(parts[i]) : part === parts[i];
      });
    });
  }

  function normalizePages(pages) {
    if (!Array.isArray(pages)) return [];
    var out = [];
    for (var i = 0; i < pages.length && out.length < 100; i++) {
      var p = pages[i];
      if (!p || !isPagePath(p.path) || !p.title) continue;
      var page = { path: p.path, title: String(p.title).slice(0, 80), description: String(p.description || "").slice(0, 200) };
      // The part of the app the page is in ("Operations"), for the context chip
      if (p.section) page.section = String(p.section).slice(0, 40);
      out.push(page);
    }
    return out;
  }

  // A list of ids kept in this browser (nothing when storage is off)
  function readList(key) {
    try {
      var list = JSON.parse(localStorage.getItem(key) || "[]");
      return Array.isArray(list) ? list.filter(function (x) { return typeof x === "string"; }) : [];
    } catch (_) { return []; }
  }

  function resolveContainer(c) {
    if (c && c.nodeType === 1) return c;
    if (typeof c === "string" && c) return document.getElementById(c);
    return null;
  }

  function Widget(cfg) {
    this.widgetId       = cfg.widgetId;
    this.apiKey         = cfg.apiKey;
    this.apiUrl         = (cfg.apiUrl || "http://localhost:5001/api/v1").replace(/\/$/, "");
    this._localeTag     = pickLocale(cfg.locale);   // e.g. "de-AT", sent to the API
    this._customStrings = cfg.strings || null;
    // Called with an in-app path (e.g. "/fleets") when the visitor presses a link to it in the
    // assistant layout, so the host app can route there itself instead of opening a new tab.
    this._onNavigate    = typeof cfg.onNavigate === "function" ? cfg.onNavigate : null;
    // Where the panel lives. With a container (an element or its id) the panel is drawn inside
    // it, always open, with no bubble: the host page shows and hides it. Without one it floats.
    this._container     = resolveContainer(cfg.container);
    this._pages         = normalizePages(cfg.pages);
    // "bubble" | "none": the floating chat button. Set per widget on the server; an init
    // option of the same name overrides it. With "none" the host opens the chat itself.
    this._launcherOverride = cfg.launcher === "bubble" || cfg.launcher === "none" ? cfg.launcher : null;
    this._launcher      = this._launcherOverride || "bubble";
    this._onOpenChange  = typeof cfg.onOpenChange === "function" ? cfg.onOpenChange : null;
    this._onExpandChange = typeof cfg.onExpandChange === "function" ? cfg.onExpandChange : null;
    // Called when the user presses "Upgrade" on the usage details or on the out-of-credit message.
    // Without it there is no such button.
    this._onUpgrade     = typeof cfg.onUpgrade === "function" ? cfg.onUpgrade : null;
    this._strings       = buildStrings(this._localeTag, this._customStrings);
    try { _trustedImgOrigins[new URL(this.apiUrl).origin] = true; } catch (e) {}
    _showImageLabel     = this._t("show_image");
    this._user          = cfg.user || null;
    this._userHash      = cfg.userHash || null;
    this._identityToken = cfg.identityToken || null;
    this._sessionToken = null;
    this._sessionTokenKey = "snkr_session_token_" + cfg.widgetId;
    if (!this._user) {
      try { this._sessionToken = localStorage.getItem(this._sessionTokenKey); } catch (_) {}
    }
    // Stable session IDs:
    //   Identified users  → deterministic "eu_{user.id}" (same across all page loads)
    //   Anonymous users   → persisted random ID in localStorage so the same visitor
    //                        is recognised across page reloads without login
    if (this._user && this._user.id) {
      this.sessionId = "eu_" + this._user.id;
    } else {
      var _anonKey = "snkr_anon_" + (cfg.widgetId || "default");
      var _anonId = null;
      try { _anonId = localStorage.getItem(_anonKey); } catch (_) {}
      if (!_anonId) {
        _anonId = uid();
        try { localStorage.setItem(_anonKey, _anonId); } catch (_) {}
      }
      this.sessionId = _anonId;
    }
    this.conversationId = null;
    this._serverHistoryLoaded = false;
    this.streaming      = false;
    this._isOpen        = false;
    this._agentBubble   = null;
    this._agentText     = "";
    this._typingEl      = null;
    // ── Feature state ─────────────────
    this._sherlockEl    = null;       // Feature 1: Sherlock panel element
    this._sherlockSteps = {};         // Feature 1: {toolName: stepEl}
    this._toolsUsed     = 0;          // Feature 1+3: tools called this turn
    this._backgrounded  = false;      // Feature 5: tab was hidden while streaming
    this._ambientFired  = {};         // Feature 4: which probes have fired
    this._pioneerKey    = "snkr_pioneer_" + (cfg.widgetId || "default");
    this._historyKey    = "snkr_hist_"    + (cfg.widgetId || "default");
    this._visHandler    = null;       // Feature 5: stored visibility handler
    this._handoffBanner = null;       // HITL: active handoff banner element
    this._handoffPollInterval = null; // HITL: polling timer during active handoff
    this._seenHandoffMsgIds = {};     // HITL: dedup operator messages during polling
    this._cfg = {
      agentName: this._t("default_agent_name"),
      agentAvatar: "",
      agentDescription: "",
      welcomeMessage: "",
      placeholder: this._t("message_placeholder"),
      primaryColor: "#79dfbc",
      suggestions: [],
      brandingText:      cfg.brandingText !== undefined ? cfg.brandingText : this._t("powered_by_ai"),
      brandingUrl:       cfg.brandingUrl  || "",
      privacyPolicyUrl:  cfg.privacyPolicyUrl  || "",
      privacyPolicyText: cfg.privacyPolicyText || this._t("privacy_text_default"),
    };
    this._attachedFile  = null;
    this._micActive        = false;
    this._recognition      = null;
    this._mediaRecorder    = null;
    this._recTimerInterval = null;
    this._recStartTime     = 0;
    this._recChunks        = [];
    this._chatEnded        = false;

    // Page-context-awareness: host-supplied context describing what the end user is
    // currently looking at. Defaults to a baseline derived from the current page, and
    // resets to that baseline on SPA navigation (see _navChangeHandler below) so stale
    // context from a previous page doesn't leak into a new one.
    this._pageContext = this._basePageContext();
    this._hasCustomContext = false; // true only once the host calls setContext()
    this._ctxBarOpen = false;       // shared expand/collapse state for the context bar(s)
    this._ctxBars = [];             // populated by _mount() — {root,summaryBtn,label,closeBtn,detail}
    var self = this;
    this._navChangeHandler = function () {
      self._clearPageContext();
    };
    global.addEventListener("synkoralocationchange", this._navChangeHandler);
    global.addEventListener("popstate", this._navChangeHandler);
    global.addEventListener("hashchange", this._navChangeHandler);

    this._mount();
    this._loadConfig();
    // An embedded panel is shown from the start; the host page decides when its element is visible.
    if (this._container) this.open();
  }

  Widget.prototype._authHeaders = function () {
    var headers = { "X-Widget-API-Key": this.apiKey };
    if (this._user) headers["X-Widget-User-Id"] = this._user.id;
    if (this._userHash) headers["X-Widget-User-Hash"] = this._userHash;
    if (this._identityToken) headers["X-Widget-Identity-Token"] = this._identityToken;
    if (this._sessionToken) headers["X-Widget-Session-Token"] = this._sessionToken;
    return headers;
  };

  Widget.prototype._basePageContext = function () {
    return { url: location.href, title: document.title };
  };

  Widget.prototype._mount = function () {
    var self = this;
    var color = "#79dfbc";

    var host = document.createElement("div");
    host.id = "snkr-" + this.widgetId;
    // Until the widget's settings arrive, nothing of either layout is drawn (see _applyConfig), so a widget
    // on the assistant layout never shows the classic screen first.
    host.classList.add("snkr-pending");
    // If the settings never come (a hung request), show the default layout rather than a blank panel
    setTimeout(function () { host.classList.remove("snkr-pending"); }, 8000);
    host.style.setProperty("--snkr-c",   color);
    host.style.setProperty("--snkr-cd",  darkenHex(color, 50));
    host.style.setProperty("--snkr-rgb", hexToRgb(color));
    host.style.setProperty("--snkr-fg",  luminance(color) > 0.4 ? "#0F172A" : "#fff");
    if (this._container) {
      // contain: inline-size keeps wide content (a table, a long word) from
      // widening the host's column; it scrolls inside the panel instead
      host.style.cssText += ";display:block;width:100%;height:100%;min-width:0;contain:inline-size;";
      this._container.appendChild(host);
    } else {
      document.body.appendChild(host);
    }
    this._host = host;

    var shadow = host.attachShadow({ mode: "open" });
    var styleEl = document.createElement("style");
    styleEl.textContent = CSS.replace(/__FONT_ORIGIN__/g, _scriptOrigin || "");
    shadow.appendChild(styleEl);

    // Toggle FAB
    var toggle = document.createElement("button");
    toggle.id = "snkr-toggle";
    toggle.setAttribute("aria-label", this._t("open_chat"));
    toggle.innerHTML = I.chat;
    // Feature 5: notification badge
    var badge = document.createElement("span");
    badge.id = "snkr-badge";
    badge.textContent = "1";
    toggle.appendChild(badge);
    this._badge = badge;
    shadow.appendChild(toggle);

    // Feature 4: ambient probe bubble (hidden by default)
    var probe = document.createElement("div");
    probe.id = "snkr-probe";
    probe.setAttribute("role", "button");
    probe.setAttribute("tabindex", "0");
    probe.addEventListener("click", function () { self.open(); probe.classList.remove("show"); });
    probe.addEventListener("keydown", function (e) { if (e.key === "Enter" || e.key === " ") { self.open(); probe.classList.remove("show"); } });
    shadow.appendChild(probe);
    this._probe = probe;

    // Panel
    var panel = document.createElement("div");
    panel.id = "snkr-panel";
    panel.setAttribute("role", "dialog");

    // Shown only while the widget's settings load
    var boot = document.createElement("div");
    boot.id = "snkr-boot";
    boot.setAttribute("aria-hidden", "true");
    boot.innerHTML = "<span></span><span></span><span></span>";
    panel.appendChild(boot);

    // ── HOME SCREEN ─────────────────────────────────────────────────────
    var home = document.createElement("div");
    home.id = "snkr-home";

    var hero = document.createElement("div");
    hero.id = "snkr-home-hero";
    hero.innerHTML =
      '<div id="snkr-home-top">' +
        '<div id="snkr-home-avatar">🤖</div>' +
        '<button id="snkr-home-close" aria-label="' + esc(this._t("close")) + '">' + I.xsm + '</button>' +
      '</div>' +
      '<div id="snkr-home-greeting">' +
        esc(this._t("greeting")) +
        '<span class="snkr-greeting-sub">' + esc(this._t("greeting_sub")) + '</span>' +
      '</div>';
    home.appendChild(hero);

    var homeCtxBar = _buildContextBarEl(this._t.bind(this));
    home.appendChild(homeCtxBar.root);

    var homeBody = document.createElement("div");
    homeBody.id = "snkr-home-body";
    // "Start a conversation" button
    var startBtn = document.createElement("button");
    startBtn.id = "snkr-start-btn";
    startBtn.innerHTML =
      '<span>' + esc(this._t("send_us_a_message")) + '</span>' +
      '<span id="snkr-start-btn-icon">' + I.arrow + '</span>';
    homeBody.appendChild(startBtn);

    var homeBranding = document.createElement("div");
    homeBranding.id = "snkr-home-branding";
    if (this._cfg.brandingText !== false) {
      var hbText = this._cfg.brandingText || this._t("powered_by_ai");
      var hbUrl  = this._cfg.brandingUrl;
      homeBranding.innerHTML = this._brandLink(hbText, hbUrl);
    }

    home.appendChild(homeBody);
    home.appendChild(homeBranding);
    panel.appendChild(home);

    // ── CHAT SCREEN ─────────────────────────────────────────────────────
    var chat = document.createElement("div");
    chat.id = "snkr-chat";

    // Chat header
    var header = document.createElement("div");
    header.id = "snkr-header";
    header.innerHTML =
      '<button id="snkr-back" aria-label="' + esc(this._t("back")) + '">' + I.back + '</button>' +
      '<div id="snkr-avatar">AI</div>' +
      '<div id="snkr-hdr-info">' +
        '<div id="snkr-hdr-name">' + esc(this._t("default_agent_name")) + '</div>' +
        '<div id="snkr-hdr-status">' + esc(this._t("status_online")) + '</div>' +
      '</div>' +
      '<div id="snkr-menu-wrap">' +
        '<button id="snkr-menu-btn" aria-label="' + esc(this._t("more_options")) + '">' + I.dots + '</button>' +
        '<div id="snkr-menu-dropdown">' +
          '<button class="snkr-menu-item" id="snkr-newchat-btn">' +
            I.newchat + '<span>' + esc(this._t("new_chat")) + '</span>' +
          '</button>' +
          '<button class="snkr-menu-item" id="snkr-viewhistory-btn">' +
            I.history + '<span>' + esc(this._t("recent_chats")) + '</span>' +
          '</button>' +
          '<button class="snkr-menu-item" id="snkr-expand-btn">' +
            I.expand + '<span>' + esc(this._t("expand_window")) + '</span>' +
          '</button>' +
          '<button class="snkr-menu-item" id="snkr-download-btn">' +
            I.download + '<span>' + esc(this._t("download_transcript")) + '</span>' +
          '</button>' +
          '<div class="snkr-menu-separator"></div>' +
          '<button class="snkr-menu-item snkr-menu-item-danger" id="snkr-endchat-btn">' +
            I.endchat + '<span>' + esc(this._t("end_chat")) + '</span>' +
          '</button>' +
        '</div>' +
      '</div>' +
      '<button id="snkr-close" aria-label="' + esc(this._t("close")) + '">' + I.xsm + '</button>';

    // Body (messages)
    var body = document.createElement("div");
    body.id = "snkr-body";
    body.style.cssText = "flex:1;display:flex;flex-direction:column;overflow:hidden;";

    var loading = document.createElement("div");
    loading.id = "snkr-loading";
    loading.innerHTML =
      '<div class="snkr-sk" style="width:120px;height:12px;"></div>' +
      '<div class="snkr-sk" style="width:80px;height:10px;margin-top:8px;"></div>';
    body.appendChild(loading);

    var messages = document.createElement("div");
    messages.id = "snkr-messages";
    messages.style.display = "none";
    body.appendChild(messages);

    // Footer with new design
    var footer = document.createElement("div");
    footer.id = "snkr-footer";

    // File preview chip (shown when file attached, above input box)
    var filePreview = document.createElement("div");
    filePreview.id = "snkr-file-preview";

    // Hidden file input
    var fileInput = document.createElement("input");
    fileInput.type = "file";
    fileInput.id = "snkr-file-input";
    fileInput.style.display = "none";
    fileInput.accept = "image/*,.pdf,.doc,.docx,.txt,.csv,.xlsx";

    var inputBox = document.createElement("div");
    inputBox.id = "snkr-input-box";
    var input = document.createElement("textarea");
    input.id = "snkr-input";
    input.rows = 1;
    input.placeholder = this._t("message_placeholder");
    input.setAttribute("aria-label", this._t("message_label"));
    var footerRow = document.createElement("div");
    footerRow.id = "snkr-footer-row";

    // Left: attach button
    var attachBtn = document.createElement("button");
    attachBtn.id = "snkr-attach-btn";
    attachBtn.setAttribute("aria-label", this._t("attach_file"));
    attachBtn.innerHTML = I.attach;

    // Right: mic + send
    var footerActions = document.createElement("div");
    footerActions.id = "snkr-footer-actions";

    // Recording indicator (shown while mic is active)
    var recIndicator = document.createElement("div");
    recIndicator.id = "snkr-rec-indicator";
    recIndicator.innerHTML = '<div class="snkr-rec-wave"><span></span><span></span><span></span><span></span><span></span></div><span id="snkr-rec-timer">0:00</span>';

    var micBtn = document.createElement("button");
    micBtn.id = "snkr-mic-btn";
    micBtn.setAttribute("aria-label", this._t("voice_input"));
    micBtn.innerHTML = I.mic;
    // Show mic for both SpeechRecognition (transcription) and MediaRecorder (voice notes)
    if (!window.SpeechRecognition && !window.webkitSpeechRecognition && !window.MediaRecorder) {
      micBtn.style.display = "none";
    }

    var sendBtn = document.createElement("button");
    sendBtn.id = "snkr-send";
    sendBtn.setAttribute("aria-label", this._t("send"));
    sendBtn.innerHTML = I.send;

    footerActions.appendChild(recIndicator);
    footerActions.appendChild(micBtn);
    footerActions.appendChild(sendBtn);
    footerRow.appendChild(attachBtn);
    footerRow.appendChild(fileInput);
    footerRow.appendChild(footerActions);
    inputBox.appendChild(input);
    inputBox.appendChild(footerRow);
    footer.appendChild(filePreview);
    footer.appendChild(inputBox);

    var branding = document.createElement("div");
    branding.id = "snkr-branding";
    if (this._cfg.brandingText !== false) {
      var bText = this._cfg.brandingText || this._t("powered_by_ai");
      var bUrl  = this._cfg.brandingUrl;
      branding.innerHTML = this._brandLink(bText, bUrl);
    }

    // Privacy bar (between header and body)
    var privacyBar = document.createElement("div");
    privacyBar.id = "snkr-privacy-bar";
    var privacyText = document.createElement("span");
    privacyText.id = "snkr-privacy-text";
    var privacyClose = document.createElement("button");
    privacyClose.id = "snkr-privacy-close";
    privacyClose.setAttribute("aria-label", this._t("dismiss"));
    privacyClose.innerHTML = I.xsm;
    privacyBar.appendChild(privacyText);
    privacyBar.appendChild(privacyClose);

    // Chat chips (suggestions inside chat, shown when empty)
    var chatChips = document.createElement("div");
    chatChips.id = "snkr-chat-chips";

    // Context chip sits directly above the input (like a "Context: X" pill
    // anchored to the composer), not up near the header — so it's mounted
    // inside the footer, right before the file-preview/input box.
    var chatCtxBar = _buildContextBarEl(this._t.bind(this));
    footer.insertBefore(chatCtxBar.root, footer.firstChild);

    chat.appendChild(header);
    chat.appendChild(privacyBar);
    chat.appendChild(body);
    chat.appendChild(chatChips);
    chat.appendChild(footer);
    chat.appendChild(branding);
    panel.appendChild(chat);

    // History overlay (covers full panel)
    var histOverlay = document.createElement("div");
    histOverlay.id = "snkr-hist-overlay";
    var histHdr = document.createElement("div");
    histHdr.id = "snkr-hist-overlay-hdr";
    var histBack = document.createElement("button");
    histBack.id = "snkr-hist-overlay-back";
    histBack.setAttribute("aria-label", this._t("back"));
    histBack.innerHTML = I.back;
    var histTitle = document.createElement("div");
    histTitle.id = "snkr-hist-overlay-title";
    histTitle.textContent = this._t("recent_chats");
    histHdr.appendChild(histBack);
    histHdr.appendChild(histTitle);
    var histBody = document.createElement("div");
    histBody.id = "snkr-hist-overlay-body";
    histOverlay.appendChild(histHdr);
    histOverlay.appendChild(histBody);
    panel.appendChild(histOverlay);

    shadow.appendChild(panel);

    // Save refs
    this._shadow      = shadow;
    this._toggle      = toggle;
    this._panel       = panel;
    this._home        = home;
    this._homeBody    = homeBody;
    this._chat        = chat;
    this._body        = body;
    this._loading     = loading;
    this._messages    = messages;
    this._input       = input;
    this._sendBtn     = sendBtn;
    this._expanded    = false;
    this._privacyBar  = privacyBar;
    this._privacyText = privacyText;
    this._chatChips   = chatChips;
    this._filePreview = filePreview;
    this._fileInput   = fileInput;
    this._attachBtn   = attachBtn;
    this._micBtn      = micBtn;
    this._recIndicator = recIndicator;
    this._histOverlay = histOverlay;
    this._histBody    = histBody;
    this._ctxBars     = [homeCtxBar, chatCtxBar];

    // Page context bar: click the summary to expand/collapse details,
    // click the close button to clear the attached context.
    this._ctxBars.forEach(function (bar) {
      bar.summaryBtn.addEventListener("click", function (e) {
        e.stopPropagation();
        self._ctxBarOpen = !self._ctxBarOpen;
        self._syncContextBar();
      });
      bar.closeBtn.addEventListener("click", function (e) {
        e.stopPropagation();
        self._clearPageContext();
      });
    });
    this._syncContextBar();

    // Code copy + image zoom (delegation)
    messages.addEventListener("click", function (e) {
      if (e.target.classList.contains("snkr-copy-btn")) {
        var btn = e.target;
        var pre = btn.closest(".snkr-pre");
        var code = pre && pre.querySelector("code");
        if (code && navigator.clipboard) {
          navigator.clipboard.writeText(code.innerText).then(function () {
            btn.textContent = self._t("copied");
            setTimeout(function () { btn.textContent = self._t("copy"); }, 1500);
          }).catch(function () {
            btn.textContent = self._t("failed");
            setTimeout(function () { btn.textContent = self._t("copy"); }, 1500);
          });
        }
      }
      if (e.target.classList.contains("snkr-img")) {
        window.open(e.target.src, "_blank");
      }
      var link = e.target.closest && e.target.closest("a, .snkr-ai-q");
      if (link) {
        var href = link.getAttribute("href") || "";
        if (link.classList.contains("snkr-ai-q") || href === "#ask") {
          e.preventDefault();
          self._ask(link.getAttribute("data-q") || link.textContent);
        } else if (self._onNavigate && href.charAt(0) === "/" && href.charAt(1) !== "/") {
          e.preventDefault();
          // With a page list from the host, only its pages open (also while the answer is still arriving)
          if (self._pages.length && !isKnownPage(self._pages, href)) return;
          try { self._onNavigate(href); } catch (err) { console.error("[SynkoraWidget] onNavigate", err); }
        }
      }
      // Click-to-load image from an untrusted host (src was scheme-checked in inlineMd)
      if (e.target.classList.contains("snkr-img-show")) {
        var img = document.createElement("img");
        img.className = "snkr-img";
        img.src = e.target.getAttribute("data-src");
        img.alt = e.target.getAttribute("data-alt") || "";
        var gate = e.target.closest(".snkr-img-gate");
        if (gate) gate.replaceWith(img);
      }
    });

    // Toggle FAB
    toggle.addEventListener("click", function (e) {
      e.stopPropagation();
      self._isOpen ? self.close() : self.open();
    });

    // Home: close
    shadow.getElementById("snkr-home-close").addEventListener("click", function (e) {
      e.stopPropagation(); self.close();
    });
    // Home: start chat
    startBtn.addEventListener("click", function (e) {
      e.stopPropagation(); self._showChat();
    });

    // Chat: back
    shadow.getElementById("snkr-back").addEventListener("click", function (e) {
      e.stopPropagation(); self._showHome();
    });
    // Chat: close
    shadow.getElementById("snkr-close").addEventListener("click", function (e) {
      e.stopPropagation(); self.close();
    });

    // Chat: ... menu toggle
    shadow.getElementById("snkr-menu-btn").addEventListener("click", function (e) {
      e.stopPropagation();
      shadow.getElementById("snkr-menu-dropdown").classList.toggle("open");
    });
    // Menu: new chat
    shadow.getElementById("snkr-newchat-btn").addEventListener("click", function (e) {
      e.stopPropagation();
      shadow.getElementById("snkr-menu-dropdown").classList.remove("open");
      self._newChat();
    });
    // Menu: recent chats
    shadow.getElementById("snkr-viewhistory-btn").addEventListener("click", function (e) {
      e.stopPropagation();
      shadow.getElementById("snkr-menu-dropdown").classList.remove("open");
      self._openHistoryOverlay();
    });
    // Menu: expand
    shadow.getElementById("snkr-expand-btn").addEventListener("click", function (e) {
      e.stopPropagation();
      self._toggleExpand();
      shadow.getElementById("snkr-menu-dropdown").classList.remove("open");
    });
    // Menu: download
    shadow.getElementById("snkr-download-btn").addEventListener("click", function (e) {
      e.stopPropagation();
      self._downloadTranscript();
      shadow.getElementById("snkr-menu-dropdown").classList.remove("open");
    });
    // Menu: end chat
    shadow.getElementById("snkr-endchat-btn").addEventListener("click", function (e) {
      e.stopPropagation();
      shadow.getElementById("snkr-menu-dropdown").classList.remove("open");
      self._endChat();
    });

    // Privacy bar: dismiss
    privacyClose.addEventListener("click", function (e) {
      e.stopPropagation();
      self._dismissPrivacy();
    });

    // Attach: open file picker
    attachBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      fileInput.click();
    });
    fileInput.addEventListener("change", function () {
      var file = fileInput.files && fileInput.files[0];
      if (file) { self._setAttachedFile(file); }
      fileInput.value = "";
    });

    // Mic: toggle voice — stop active recording or start new one
    micBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      if (!self._micActive) {
        self._startMic();
      } else if (self._mediaRecorder) {
        self._stopVoiceNote();
      } else {
        self._stopMic();
      }
    });

    // History overlay: back
    histBack.addEventListener("click", function (e) {
      e.stopPropagation();
      self._closeHistoryOverlay();
    });

    // Send
    sendBtn.addEventListener("click", function (e) { e.stopPropagation(); self._send(); });
    input.addEventListener("keydown", function (e) {
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); self._send(); }
    });
    input.addEventListener("input", function () {
      input.style.height = "auto";
      input.style.height = Math.min(input.scrollHeight, 120) + "px";
      sendBtn.classList.toggle("snkr-send-active", input.value.trim().length > 0);
    });

    if (this._container) panel.classList.add("snkr-embedded");
    this._applyLauncher();

    // Close panel on outside click, also close dropdown. Only for the floating panel opened from
    // the bubble: an embedded panel, or one the host opens from its own button, stays open.
    document.addEventListener("click", function (e) {
      if (self._isOpen && !self._container && self._launcher === "bubble" && !panel.contains(e.target) && e.target !== host) {
        self.close();
      } else {
        var dd = shadow.getElementById("snkr-menu-dropdown");
        if (dd && !shadow.getElementById("snkr-menu-wrap").contains(e.target)) {
          dd.classList.remove("open");
        }
      }
    });
  };

  Widget.prototype._showHome = function () {
    if (this._assistant) { this._showChat(); return; }
    this._home.style.display = "flex";
    this._chat.classList.remove("active");
    this._buildHistorySection();
  };

  Widget.prototype._showChat = function () {
    this._home.style.display = "none";
    this._chat.classList.add("active");
    this._updatePrivacyBar();
    this._updateChatChips();
    this._input.focus();
  };

  Widget.prototype._toggleExpand = function () {
    this._expanded = !this._expanded;
    this._panel.classList.toggle("snkr-expanded", this._expanded);
    var expandBtn = this._shadow.getElementById("snkr-expand-btn");
    if (expandBtn) {
      expandBtn.innerHTML = (this._expanded ? I.compress : I.expand) + '<span>' + esc(this._t(this._expanded ? "collapse_window" : "expand_window")) + '</span>';
    }
  };

  Widget.prototype._downloadTranscript = function () {
    var cfg = this._cfg;
    var youLabel = this._t("you");
    var rows = this._messages.querySelectorAll(".snkr-row");
    var lines = [this._t("transcript_title", { agent: cfg.agentName }), new Date().toLocaleString(this._localeTag), "─".repeat(40), ""];
    rows.forEach(function (row) {
      var isUser = row.classList.contains("user");
      var bubble = row.querySelector(".snkr-bubble");
      var ts = row.querySelector(".snkr-ts");
      if (!bubble) return;
      var speaker = isUser ? youLabel : cfg.agentName;
      var time = ts ? ts.textContent : "";
      lines.push("[" + speaker + (time ? " · " + time : "") + "]");
      lines.push(bubble.innerText || bubble.textContent || "");
      lines.push("");
    });
    var blob = new Blob([lines.join("\n")], { type: "text/plain" });
    var url = URL.createObjectURL(blob);
    var a = document.createElement("a");
    a.href = url;
    a.download = "chat-transcript-" + new Date().toISOString().slice(0, 10) + ".txt";
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { document.body.removeChild(a); URL.revokeObjectURL(url); }, 1000);
  };

  // ── Chat history + new session ────────────────────────────────────────────────

  Widget.prototype._saveToHistory = function () {
    var rows = this._messages.querySelectorAll(".snkr-row");
    if (rows.length === 0) return;
    // Use server conversation_id when available; fall back to client session_id so
    // anonymous sessions are also persisted.
    var histId = this.conversationId || ("ses_" + this.sessionId);
    var messages = [];
    rows.forEach(function (row) {
      var bubble = row.querySelector(".snkr-bubble");
      if (!bubble) return;
      // Store the raw message text, never rendered HTML: anything on the host page can write
      // to its localStorage, so history is re-rendered through the safe renderer on restore.
      var raw = bubble._snkrRaw || { text: bubble.innerText || bubble.textContent || "", fmt: "text" };
      if (!raw.text && !bubble._snkrCharts) return;
      var entry = {
        role: row.classList.contains("user") ? "user" : "agent",
        text: String(raw.text),
        fmt: raw.fmt === "md" ? "md" : "text",
      };
      if (raw.op) entry.op = true;
      if (bubble._snkrCharts) entry.charts = bubble._snkrCharts;
      messages.push(entry);
    });
    if (messages.length === 0) return;
    // Use first user message as preview
    var preview = "";
    for (var i = 0; i < messages.length; i++) {
      if (messages[i].role === "user") {
        preview = messages[i].text.slice(0, 80);
        break;
      }
    }
    try {
      var history = JSON.parse(localStorage.getItem(this._historyKey) || "[]");
      // Replace existing entry for the same ID
      history = history.filter(function (h) { return h.conversationId !== histId; });
      history.unshift({ conversationId: histId, preview: preview, timestamp: Date.now(), messages: messages });
      history = history.slice(0, 8);
      localStorage.setItem(this._historyKey, JSON.stringify(history));
    } catch (_) {}
  };

  Widget.prototype._newChat = function () {
    this._saveToHistory();
    this.conversationId = null;
    this.sessionId = uid();
    this._sherlockEl = null;
    this._sherlockSteps = {};
    this._toolsUsed = 0;
    this._chatEnded = false;
    this._serverHistoryLoaded = false;
    this._clearAttachedFile();
    while (this._messages.firstChild) { this._messages.removeChild(this._messages.firstChild); }
    this._showHome();
  };

  // Renders a message into a bubble through the safe renderers and remembers the raw text
  // so _saveToHistory can persist text instead of HTML.
  Widget.prototype._fillBubble = function (bubble, text, fmt, op) {
    text = String(text || "");
    var html = fmt === "md" ? mdParse(text, false, this._t("copy")) : esc(text);
    if (op) {
      html = "<strong style=\"font-size:11px;color:#6b7280;display:block;margin-bottom:3px;\">" + esc(this._t("support")) + "</strong>" + html;
    }
    bubble.innerHTML = html;
    bubble._snkrRaw = { text: text, fmt: fmt === "md" ? "md" : "text", op: !!op };
    if (this._assistant && fmt === "md" && !op) this._decorateAnswer(bubble, false);
  };

  Widget.prototype._resumeConversation = function (item) {
    this.conversationId = item.conversationId;
    while (this._messages.firstChild) { this._messages.removeChild(this._messages.firstChild); }
    var self = this;
    (item.messages || []).forEach(function (m) {
      // Entries saved by older versions hold rendered HTML only; those are dropped, not injected.
      if (!m || typeof m.text !== "string") return;
      var isUser = m.role === "user";
      var bubble = self._row(isUser ? "user" : "agent");
      self._fillBubble(bubble, m.text, !isUser && m.fmt === "md" ? "md" : "text", !isUser && !!m.op);
      // charts come back through the same checks as a fresh one: this storage is not trusted
      if (!isUser && Array.isArray(m.charts)) self._addCharts(bubble, m.charts);
    });
    this._showChat();
    this._scroll();
  };

  // ── Server history (identified users) ────────────────────────────────────────

  // Replaces the chat with messages from the server.
  Widget.prototype._fillServerMessages = function (msgs) {
    var self = this;
    while (this._messages.firstChild) { this._messages.removeChild(this._messages.firstChild); }
    msgs.forEach(function (m) {
      // DB roles are uppercase enum values: USER, ASSISTANT, OPERATOR
      var roleRaw = (m.role && m.role.value) ? m.role.value : String(m.role || "");
      var roleUp = roleRaw.toUpperCase();
      var isUser = roleUp === "USER";
      var isOperator = roleUp === "OPERATOR";
      if (isOperator) {
        self._fillBubble(self._row("agent"), m.content, "md", true);
      } else {
        var bubble = self._row(isUser ? "user" : "agent");
        self._fillBubble(bubble, m.content, isUser ? "text" : "md", false);
        if (isUser) self._userContext(bubble, m.context);
        else self._addCharts(bubble, m.charts);
      }
    });
  };

  // The signed-in user's past conversations from the server (the same list the mobile apps
  // show), in the history overlay. Picking one opens it.
  Widget.prototype._openServerHistory = function () {
    if (this._assistant) { this._openAiDrawer(); return; }
    var self = this;
    var body = this._histBody;
    var note = function (key) {
      while (body.firstChild) { body.removeChild(body.firstChild); }
      var el = document.createElement("div");
      el.className = "snkr-hist-ol-empty";
      el.textContent = key ? self._t(key) : "";
      body.appendChild(el);
    };
    note("");
    this._histOverlay.classList.add("open");
    fetch(this.apiUrl + "/widgets/sessions?page_size=20", { headers: this._authHeaders() })
      .then(function (res) { return res.ok ? res.json() : null; })
      .then(function (json) {
        var payload = (json && json.data) || json || {};
        var sessions = Array.isArray(payload.sessions) ? payload.sessions : [];
        if (!sessions.length) { note("no_previous_conversations"); return; }
        while (body.firstChild) { body.removeChild(body.firstChild); }
        sessions.forEach(function (item) {
          if (!item || !item.id) return;
          var btn = document.createElement("button");
          btn.className = "snkr-hist-ol-item" + (item.id === self.conversationId ? " is-current" : "");
          btn.innerHTML =
            '<div class="snkr-hist-ol-content">' +
              '<div class="snkr-hist-ol-preview">' + esc(item.first_message || self._t("conversation")) + '</div>' +
              '<div class="snkr-hist-ol-time">' + esc(self._ago(Date.parse(item.last_activity_at))) + '</div>' +
            '</div>' +
            '<span class="snkr-hist-ol-chevron">' + I.chevron + '</span>';
          btn.addEventListener("click", function (e) {
            e.stopPropagation();
            self._closeHistoryOverlay();
            if (item.id !== self.conversationId) self._openServerConversation(item.id);
          });
          body.appendChild(btn);
        });
      })
      .catch(function () { note("no_previous_conversations"); });
  };

  // Recent chats in the assistant layout: a drawer from the left, grouped by day, each with the page it was
  // asked about, and a way to delete one.
  Widget.prototype._openAiDrawer = function () {
    var self = this;
    var drawer = this._aiDrawer;
    if (!drawer) {
      drawer = this._aiDrawer = document.createElement("aside");
      drawer.id = "snkr-ai-drawer";
      drawer.setAttribute("aria-label", this._t("recent_chats"));
      drawer.innerHTML =
        '<div class="snkr-ai-dr-head"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>' +
        '<h3></h3><button type="button" class="snkr-ai-hdr-btn">' + X_ICON + '</button></div>' +
        '<div class="snkr-ai-dr-new"><button type="button"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg><span></span></button></div>' +
        '<div class="snkr-ai-dr-body"></div>';
      drawer.querySelector("h3").textContent = this._t("recent_chats");
      var close = drawer.querySelector(".snkr-ai-dr-head button");
      close.setAttribute("aria-label", this._t("ai_close_chats"));
      close.title = this._t("ai_close_chats");
      close.addEventListener("click", function (e) { e.stopPropagation(); self._closeAiDrawer(); });
      drawer.querySelector(".snkr-ai-dr-new span").textContent = this._t("new_chat");
      drawer.querySelector(".snkr-ai-dr-new button").addEventListener("click", function (e) {
        e.stopPropagation();
        self._closeAiDrawer();
        if (!self.streaming) self._newChat();
      });
      drawer.addEventListener("keydown", function (e) {
        if (e.key === "Escape") { e.stopPropagation(); self._closeAiDrawer(); }
      });
      var scrim = this._aiScrim = document.createElement("div");
      scrim.id = "snkr-ai-scrim";
      scrim.addEventListener("click", function (e) { e.stopPropagation(); self._closeAiDrawer(); });
      this._panel.appendChild(drawer);
      this._panel.appendChild(scrim);
    }
    var body = drawer.querySelector(".snkr-ai-dr-body");
    body.innerHTML = "";
    drawer.classList.add("open");
    drawer.querySelector(".snkr-ai-dr-head button").focus();
    var empty = function () {
      body.innerHTML = '<p class="snkr-ai-dr-empty"></p>';
      body.firstChild.textContent = self._t("ai_no_chats");
    };
    fetch(this.apiUrl + "/widgets/sessions?page_size=30", { headers: this._authHeaders() })
      .then(function (res) { return res.ok ? res.json() : null; })
      .then(function (json) {
        var payload = (json && json.data) || json || {};
        var sessions = (Array.isArray(payload.sessions) ? payload.sessions : []).filter(function (s) { return s && s.id; });
        if (!sessions.length) { empty(); return; }
        var today = new Date().toDateString();
        var groups = [{ label: self._t("ai_today"), items: [] }, { label: self._t("ai_earlier"), items: [] }];
        sessions.forEach(function (s) {
          var at = Date.parse(s.last_activity_at || s.created_at) || 0;
          groups[new Date(at).toDateString() === today ? 0 : 1].items.push({ s: s, at: at });
        });
        body.innerHTML = "";
        groups.forEach(function (g) {
          if (!g.items.length) return;
          var head = document.createElement("div");
          head.className = "snkr-ai-dr-group";
          head.textContent = g.label;
          var ul = document.createElement("ul");
          ul.className = "snkr-ai-dr-list";
          g.items.forEach(function (it) {
            var s = it.s;
            var title = s.first_message || self._t("conversation");
            var li = document.createElement("li");
            li.className = "snkr-ai-dr-row" + (s.id === self.conversationId ? " is-current" : "");
            li.innerHTML = '<button type="button" class="snkr-ai-dr-open"><span class="snkr-ai-dr-title"></span><span class="snkr-ai-dr-meta"></span></button>' +
              '<button type="button" class="snkr-ai-dr-del">' + X_ICON + '</button>';
            li.querySelector(".snkr-ai-dr-title").textContent = title;
            li.querySelector(".snkr-ai-dr-meta").textContent = (s.context ? s.context + " · " : "") + self._ago(it.at);
            li.querySelector(".snkr-ai-dr-open").addEventListener("click", function (e) {
              e.stopPropagation();
              self._closeAiDrawer();
              if (s.id !== self.conversationId) self._openServerConversation(s.id);
            });
            var del = li.querySelector(".snkr-ai-dr-del");
            del.setAttribute("aria-label", self._t("ai_delete_chat", { title: title }));
            del.title = self._t("ai_delete_chat", { title: title });
            del.addEventListener("click", function (e) {
              e.stopPropagation();
              del.disabled = true;
              fetch(self.apiUrl + "/widgets/sessions/" + encodeURIComponent(s.id), { method: "DELETE", headers: self._authHeaders() })
                .then(function (res) {
                  del.disabled = false;
                  if (!res.ok) return;
                  ul.removeChild(li);
                  if (!ul.children.length) { body.removeChild(head); body.removeChild(ul); }
                  if (!body.querySelector(".snkr-ai-dr-row")) empty();
                  if (s.id === self.conversationId && !self.streaming) self._newChat();
                })
                .catch(function () { del.disabled = false; });
            });
            ul.appendChild(li);
          });
          body.appendChild(head);
          body.appendChild(ul);
        });
      })
      .catch(empty);
  };

  Widget.prototype._closeAiDrawer = function () {
    if (!this._aiDrawer || !this._aiDrawer.classList.contains("open")) return;
    this._aiDrawer.classList.remove("open");
    var hist = this._shadow.getElementById("snkr-ai-hist");
    if (hist) hist.focus();
  };

  Widget.prototype._openServerConversation = function (conversationId) {
    var self = this;
    if (this.streaming) return;
    var url = this.apiUrl + "/widgets/chat/history?conversation_id=" + encodeURIComponent(conversationId) +
      "&external_user_id=" + encodeURIComponent(this._user.id);
    fetch(url, { headers: this._authHeaders() })
      .then(function (res) { return res.ok ? res.json() : null; })
      .then(function (json) {
        var data = json && json.data;
        var msgs = data && Array.isArray(data.messages) ? data.messages : [];
        if (!msgs.length || self.streaming) return;
        self.conversationId = (data && data.conversation_id) || conversationId;
        self._chatEnded = false;
        self._fillServerMessages(msgs);
        self._showChat();
        self._scroll();
      })
      .catch(function () {});
  };

  Widget.prototype._loadServerHistory = function (forceChat) {
    var self = this;
    var url = this.apiUrl + "/widgets/chat/history?external_user_id=" + encodeURIComponent(this._user.id);

    fetch(url, {
      headers: this._authHeaders(),
    })
      .then(function (res) { return res.ok ? res.json() : null; })
      .then(function (json) {
        var data = json && json.data;
        var msgs = data && Array.isArray(data.messages) ? data.messages : [];
        var convId = data && data.conversation_id;

        if (msgs.length === 0) {
          // No server history — show home screen as usual, unless the caller
          // explicitly asked to land straight in the (empty) chat view.
          if (forceChat) {
            self._showChat();
          } else {
            self._showHome();
            self._checkPioneer();
          }
          return;
        }

        self._fillServerMessages(msgs);

        // Persist to localStorage so "Recent chats" shows this conversation
        if (convId) {
          self.conversationId = convId;
          self._saveToHistory();
        }

        // Go straight to chat — user has an existing conversation
        self._showChat();
        self._scroll();
      })
      .catch(function () {
        // Network error: fall back to home screen, unless the caller explicitly
        // asked to land straight in the (empty) chat view.
        if (forceChat) {
          self._showChat();
        } else {
          self._showHome();
          self._checkPioneer();
        }
      });
  };

  Widget.prototype._buildHistorySection = function () {
    var old = this._shadow.getElementById("snkr-history-section");
    if (old) old.parentNode.removeChild(old);
    var history = [];
    try { history = JSON.parse(localStorage.getItem(this._historyKey) || "[]"); } catch (_) {}

    var self = this;
    var section = document.createElement("div");
    section.id = "snkr-history-section";

    // Header row: label + "View all" button
    var labelRow = document.createElement("div");
    labelRow.className = "snkr-history-label-row";
    var label = document.createElement("div");
    label.className = "snkr-history-label";
    label.textContent = self._t("recent_conversations");
    var viewAll = document.createElement("button");
    viewAll.className = "snkr-history-viewall";
    viewAll.textContent = self._t("view_all");
    viewAll.addEventListener("click", function (e) {
      e.stopPropagation();
      self._openHistoryOverlay();
    });
    labelRow.appendChild(label);
    labelRow.appendChild(viewAll);
    section.appendChild(labelRow);

    if (history.length === 0) {
      var empty = document.createElement("div");
      empty.className = "snkr-history-empty";
      empty.textContent = self._t("no_previous_conversations");
      section.appendChild(empty);
    } else {
      history.slice(0, 5).forEach(function (item) {
        var btn = document.createElement("button");
        btn.className = "snkr-history-item";
        var timeStr = self._ago(item.timestamp);
        btn.innerHTML =
          '<span class="snkr-history-dot"></span>' +
          '<span class="snkr-history-content">' +
            '<div class="snkr-history-preview">' + esc(item.preview || self._t("conversation")) + '</div>' +
            '<div class="snkr-history-time">' + esc(timeStr) + '</div>' +
          '</span>' +
          '<span class="snkr-history-chevron">' + I.chevron + '</span>';
        btn.addEventListener("click", function (e) {
          e.stopPropagation();
          self._resumeConversation(item);
        });
        section.appendChild(btn);
      });
    }

    var homeBody = this._shadow.getElementById("snkr-home-body");
    if (homeBody) homeBody.appendChild(section);
  };

  // ── Privacy bar ───────────────────────────────────────────────────────────────

  Widget.prototype._privacyDismissKey = function () {
    return "snkr_priv_" + (this.widgetId || "default");
  };

  Widget.prototype._updatePrivacyBar = function () {
    var cfg = this._cfg;
    var privacyUrl = safeHttpUrl(cfg.privacyPolicyUrl);
    if (!privacyUrl) return; // Not configured (or not an http(s) URL) — don't show
    var dismissed = false;
    try { dismissed = !!localStorage.getItem(this._privacyDismissKey()); } catch (_) {}
    if (dismissed) return;

    var text = cfg.privacyPolicyText || this._t("privacy_text_default");
    this._privacyText.innerHTML =
      I.shield + " " + esc(text) + ' <a href="' + esc(privacyUrl) +
      '" target="_blank" rel="noopener noreferrer">' + esc(this._t("privacy_policy")) + '</a>';
    this._privacyBar.classList.add("show");
  };

  Widget.prototype._dismissPrivacy = function () {
    this._privacyBar.classList.remove("show");
    try { localStorage.setItem(this._privacyDismissKey(), "1"); } catch (_) {}
  };

  // ── Page context bar ─────────────────────────────────────────────────────────

  Widget.prototype._setPageContext = function (context) {
    this._pageContext = context || null;
    this._hasCustomContext = !!context;
    this._ctxOff = false;
    this._ctxBarOpen = false; // start collapsed on every new context
    this._syncContextBar();
  };

  Widget.prototype._clearPageContext = function () {
    this._pageContext = this._basePageContext();
    this._hasCustomContext = false;
    this._ctxOff = false;
    this._ctxBarOpen = false;
    this._syncContextBar();
  };

  // The page the panel is beside, from the host's pages: the longest path the address starts with.
  Widget.prototype._currentPage = function () {
    var here = [location.pathname, location.hash.replace(/^#!?/, "")];
    var best = null;
    (this._pages || []).forEach(function (p) {
      var hit = here.some(function (h) {
        return h === p.path || (p.path !== "/" && h.indexOf(p.path.replace(/\/$/, "") + "/") === 0);
      });
      if (hit && (!best || p.path.length > best.path.length)) best = p;
    });
    return best;
  };

  // What the context chip shows: "Trips | Trip 4411" on a record (the host's setContext label or summary),
  // "Operations | Tasks" on a page of a section, else the page's name. Null when there is nothing to name.
  Widget.prototype._aiContext = function () {
    var ctx = this._hasCustomContext ? this._pageContext : null;
    var page = this._currentPage();
    var detail = ctx ? String(ctx.label || _contextLabel(ctx, this._t.bind(this))).slice(0, 80) : "";
    if (!page && !detail) return null;
    var title = page ? page.title : detail;
    var label = page && detail ? page.title + " | " + detail
      : page && page.section && page.section !== page.title ? page.section + " | " + page.title
      : title;
    return { title: title, label: label };
  };

  Widget.prototype._renderContextChip = function () {
    var slot = this._aiCtx;
    if (!slot) return;
    var self = this;
    var ctx = this._aiContext();
    slot.innerHTML = "";
    this._input.placeholder = ctx && !this._ctxOff ? this._t("ai_ask_about", { title: ctx.title }) : this._cfg.placeholder || this._t("message_placeholder");
    if (!ctx) return;
    var plus = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg>';
    if (this._ctxOff) {
      var add = document.createElement("button");
      add.type = "button";
      add.className = "snkr-ai-ctx-add";
      add.innerHTML = plus + "<span></span>";
      add.querySelector("span").textContent = this._t("ai_add_context", { label: ctx.label });
      add.addEventListener("click", function (e) {
        e.stopPropagation();
        self._ctxOff = false;
        self._renderContextChip();
        var x = slot.querySelector(".snkr-ai-ctx-x");
        if (x) x.focus();
      });
      slot.appendChild(add);
      return;
    }
    var chip = document.createElement("div");
    chip.className = "snkr-ai-ctx";
    chip.innerHTML = AI_PIN + '<span></span><span class="snkr-ai-ctx-pill">' + aiIcon("pin") + '<span></span></span>' +
      '<button type="button" class="snkr-ai-ctx-x">' + I.xsm + '</button>';
    chip.querySelector("span").textContent = this._t("ai_context");
    var pill = chip.querySelector(".snkr-ai-ctx-pill");
    pill.title = ctx.label;
    pill.querySelector("span:last-child").textContent = ctx.label;
    var x = chip.querySelector(".snkr-ai-ctx-x");
    x.title = this._t("ai_remove_context");
    x.setAttribute("aria-label", this._t("ai_remove_context"));
    x.addEventListener("click", function (e) {
      e.stopPropagation();
      self._ctxOff = true;
      self._renderContextChip();
      var back = slot.querySelector(".snkr-ai-ctx-add");
      if (back) back.focus();
    });
    slot.appendChild(chip);
  };

  // The page context sent with a question: none when the user took the page off, and the chip's label with it
  // (kept with the question, for its label in the chat and in recent chats)
  Widget.prototype._contextToSend = function () {
    if (!this._assistant) return this._pageContext || undefined;
    if (this._ctxOff) return undefined;
    var ctx = this._aiContext();
    var out = {};
    var base = this._pageContext || {};
    Object.keys(base).forEach(function (k) { out[k] = base[k]; });
    if (ctx) out.label = ctx.label;
    return out;
  };

  Widget.prototype._syncContextBar = function () {
    if (this._assistant) this._renderContextChip();
    if (!this._ctxBars) return; // called before _mount() finished wiring refs
    var ctx = this._hasCustomContext ? this._pageContext : null;
    var label = _contextLabel(ctx, this._t.bind(this));
    var rows = _contextRows(ctx);
    var open = this._ctxBarOpen;

    this._ctxBars.forEach(function (bar) {
      bar.root.classList.toggle("show", !!ctx);
      bar.root.classList.toggle("open", !!ctx && open);
      bar.label.textContent = label;
      bar.summaryBtn.setAttribute("aria-expanded", open ? "true" : "false");

      while (bar.detail.firstChild) bar.detail.removeChild(bar.detail.firstChild);
      rows.forEach(function (row) {
        var r = document.createElement("div");
        r.className = "snkr-ctx-row";
        var k = document.createElement("span");
        k.className = "snkr-ctx-row-k";
        k.textContent = row.label + ":";
        var v = document.createElement("span");
        v.className = "snkr-ctx-row-v";
        v.textContent = row.value;
        r.appendChild(k);
        r.appendChild(v);
        bar.detail.appendChild(r);
      });
    });
  };

  // ── Chat chips (in-chat suggestions) ─────────────────────────────────────────

  Widget.prototype._updateChatChips = function () {
    var chips = this._chatChips;
    if (this._assistant) { chips.classList.remove("show"); this._renderWelcome(); return; }
    // Only show if no messages yet and suggestions configured
    var hasMessages = this._messages.querySelectorAll(".snkr-row").length > 0;
    var suggestions = this._cfg.suggestions || [];
    if (hasMessages || suggestions.length === 0 || this._chatEnded) {
      chips.classList.remove("show");
      return;
    }
    // Rebuild
    while (chips.firstChild) { chips.removeChild(chips.firstChild); }

    var label = document.createElement("div");
    label.className = "snkr-chat-chips-label";
    label.textContent = this._t("suggestions");
    chips.appendChild(label);

    var row = document.createElement("div");
    row.className = "snkr-chat-chips-row";
    var self = this;
    suggestions.slice(0, 6).forEach(function (s) {
      var btn = document.createElement("button");
      btn.className = "snkr-chat-chip-btn";
      btn.textContent = s.title || s;
      btn.addEventListener("click", function (e) {
        e.stopPropagation();
        chips.classList.remove("show");
        self._input.value = s.title || s;
        self._input.dispatchEvent(new Event("input"));
        self._send();
      });
      row.appendChild(btn);
    });
    chips.appendChild(row);
    chips.classList.add("show");
  };

  // ── End chat ──────────────────────────────────────────────────────────────────

  Widget.prototype._endChat = function () {
    if (this._chatEnded) return;
    this._chatEnded = true;
    this._saveToHistory();
    this._chatChips.classList.remove("show");

    // Show divider + ended banner in messages area
    var divider = document.createElement("div");
    divider.className = "snkr-divider-line";
    divider.innerHTML = "<span>" + esc(this._t("chat_ended")) + "</span>";
    this._messages.appendChild(divider);

    var wrap = document.createElement("div");
    wrap.className = "snkr-ended-wrap";
    var self = this;
    wrap.innerHTML =
      '<div class="snkr-ended-ring">' + I.endchat + '</div>' +
      '<div class="snkr-ended-title">' + esc(this._t("conversation_ended")) + '</div>' +
      '<div class="snkr-ended-sub">' + esc(this._t("history_saved")) + '</div>';
    var restartBtn = document.createElement("button");
    restartBtn.className = "snkr-restart-btn";
    restartBtn.innerHTML = I.newchat + " <span>" + esc(this._t("start_new_conversation")) + "</span>";
    restartBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      self._newChat();
      self._showChat();
    });
    wrap.appendChild(restartBtn);
    this._messages.appendChild(wrap);
    this._scroll();

    // Disable input
    this._input.disabled = true;
    this._sendBtn.disabled = true;
  };

  // ── History overlay ───────────────────────────────────────────────────────────

  Widget.prototype._openHistoryOverlay = function () {
    var self = this;
    var body = this._histBody;
    // Rebuild list
    while (body.firstChild) { body.removeChild(body.firstChild); }

    var history = [];
    try { history = JSON.parse(localStorage.getItem(this._historyKey) || "[]"); } catch (_) {}

    if (history.length === 0) {
      var empty = document.createElement("div");
      empty.className = "snkr-hist-ol-empty";
      empty.textContent = self._t("no_previous_conversations");
      body.appendChild(empty);
    } else {
      history.forEach(function (item) {
        var timeStr = self._ago(item.timestamp);

        var btn = document.createElement("button");
        btn.className = "snkr-hist-ol-item";
        btn.innerHTML =
          '<div class="snkr-hist-ol-dot">' + I.history + '</div>' +
          '<div class="snkr-hist-ol-content">' +
            '<div class="snkr-hist-ol-preview">' + esc(item.preview || self._t("conversation")) + '</div>' +
            '<div class="snkr-hist-ol-time">' + esc(timeStr) + '</div>' +
          '</div>' +
          '<span class="snkr-hist-ol-chevron">' + I.chevron + '</span>';
        btn.addEventListener("click", function (e) {
          e.stopPropagation();
          self._closeHistoryOverlay();
          self._resumeConversation(item);
        });
        body.appendChild(btn);
      });
    }

    this._histOverlay.classList.add("open");
  };

  Widget.prototype._closeHistoryOverlay = function () {
    this._histOverlay.classList.remove("open");
  };

  // ── File attachment ───────────────────────────────────────────────────────────

  Widget.prototype._setAttachedFile = function (file) {
    this._attachedFile = file;
    var preview = this._filePreview;
    while (preview.firstChild) { preview.removeChild(preview.firstChild); }

    var chip = document.createElement("div");
    chip.className = "snkr-file-chip";
    var self = this;
    chip.innerHTML =
      '<span class="snkr-file-chip-icon">' + I.fileicon + '</span>' +
      '<span class="snkr-file-chip-name">' + esc(file.name) + '</span>';
    var removeBtn = document.createElement("button");
    removeBtn.className = "snkr-file-remove";
    removeBtn.setAttribute("aria-label", this._t("remove"));
    removeBtn.innerHTML = I.xsm;
    removeBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      self._clearAttachedFile();
    });
    chip.appendChild(removeBtn);
    preview.appendChild(chip);
    preview.classList.add("show");
  };

  Widget.prototype._clearAttachedFile = function () {
    this._attachedFile = null;
    this._filePreview.classList.remove("show");
    while (this._filePreview.firstChild) {
      this._filePreview.removeChild(this._filePreview.firstChild);
    }
  };

  // ── Voice input ───────────────────────────────────────────────────────────────

  Widget.prototype._startRecIndicator = function () {
    var self = this;
    this._recStartTime = Date.now();
    this._recIndicator.classList.add("show");
    var timerEl = this._shadow.getElementById("snkr-rec-timer");
    this._recTimerInterval = setInterval(function () {
      var secs = Math.floor((Date.now() - self._recStartTime) / 1000);
      var m = Math.floor(secs / 60);
      var s = secs % 60;
      if (timerEl) timerEl.textContent = m + ":" + (s < 10 ? "0" : "") + s;
    }, 500);
  };

  Widget.prototype._stopRecIndicator = function () {
    this._recIndicator.classList.remove("show");
    if (this._recTimerInterval) {
      clearInterval(this._recTimerInterval);
      this._recTimerInterval = null;
    }
    var timerEl = this._shadow.getElementById("snkr-rec-timer");
    if (timerEl) timerEl.textContent = "0:00";
  };

  Widget.prototype._startMic = function () {
    var SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    // If SpeechRecognition is available use it for real-time transcription.
    // Otherwise fall back to MediaRecorder to capture a voice note.
    if (SpeechRecognition) {
      this._startSpeechRecognition(SpeechRecognition);
    } else {
      this._startVoiceNote();
    }
  };

  Widget.prototype._startSpeechRecognition = function (SpeechRecognition) {
    if (!SpeechRecognition) return;
    // SpeechRecognition manages its own mic permission prompt — no getUserMedia
    // pre-flight needed. The onerror handler falls back to MediaRecorder if the
    // speech service is blocked or unavailable.
    this._doSpeechRecognition(SpeechRecognition);
  };

  Widget.prototype._doSpeechRecognition = function (SpeechRecognition) {
    var self = this;
    var rec = new SpeechRecognition();
    // continuous = true: keep listening until the user clicks stop.
    // With false the browser silently auto-stops after a brief pause.
    rec.continuous = true;
    rec.interimResults = true;
    rec.lang = this._localeTag || navigator.language || "en-US";

    rec.onstart = function () {
      self._micActive = true;
      self._micBtn.classList.add("recording");
      self._micBtn.innerHTML = I.micoff;
      self._micBtn.setAttribute("aria-label", self._t("stop_recording"));
      self._startRecIndicator();
    };

    rec.onresult = function (e) {
      var transcript = "";
      for (var i = e.resultIndex; i < e.results.length; i++) {
        transcript += e.results[i][0].transcript;
      }
      self._input.value = transcript;
      self._input.style.height = "auto";
      self._input.style.height = Math.min(self._input.scrollHeight, 120) + "px";
      self._sendBtn.classList.toggle("snkr-send-active", transcript.trim().length > 0);
    };

    rec.onerror = function (e) {
      console.warn("[SynkoraWidget] SpeechRecognition error:", e.error);
      // no-speech is benign — keep listening, don't reset the UI
      if (e.error === "no-speech") return;
      // Null ref BEFORE stopping so onend doesn't loop back in
      self._recognition = null;
      try { rec.stop(); } catch (_) {}
      self._stopMicUI();
      // For any SpeechRecognition denial (not-allowed on HTTP, service-not-allowed,
      // network error), fall back to MediaRecorder voice note. MediaRecorder uses
      // getUserMedia which works on http://localhost. If the mic is truly blocked
      // at the OS/browser level, getUserMedia will fail and show the right message.
      self._startVoiceNote();
    };

    rec.onend = function () {
      // onend fires after manual stop AND after onerror.
      // If _micActive is already false, cleanup already ran — just auto-send.
      if (self._micActive) {
        self._recognition = null;
        self._stopMicUI();
      }
      if (self._input.value.trim()) { self._send(); }
    };

    this._recognition = rec;
    try {
      rec.start();
    } catch (_) {
      this._recognition = null;
      this._stopMicUI();
    }
  };

  Widget.prototype._stopMic = function () {
    // Null the reference first so the onend callback doesn't re-enter
    var rec = this._recognition;
    this._recognition = null;
    this._stopMicUI();
    if (rec) { try { rec.stop(); } catch (_) {} }
    // Auto-send whatever was transcribed
    if (this._input.value.trim()) { this._send(); }
  };

  Widget.prototype._stopMicUI = function () {
    this._micActive = false;
    this._micBtn.classList.remove("recording");
    this._micBtn.innerHTML = I.mic;
    this._micBtn.setAttribute("aria-label", this._t("voice_input"));
    this._stopRecIndicator();
  };

  Widget.prototype._showMicBlocked = function () {
    // Microphone blocked — could be OS-level (macOS System Settings → Privacy →
    // Microphone → enable the browser) or browser-level (site settings).
    var isMac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
    var msg = isMac
      ? this._t("mic_blocked_mac")
      : this._t("mic_blocked");
    var orig = this._input.placeholder;
    this._input.placeholder = msg;
    var self = this;
    setTimeout(function () { self._input.placeholder = self._cfg.placeholder || orig; }, 6000);
  };

  // ── Voice note (MediaRecorder fallback) ───────────────────────────────────────

  Widget.prototype._startVoiceNote = function () {
    if (!window.MediaRecorder || !navigator.mediaDevices) return;
    var self = this;

    navigator.mediaDevices.getUserMedia({ audio: true }).then(function (stream) {

      self._recChunks = [];
      var mr = new window.MediaRecorder(stream);
      self._mediaRecorder = mr;
      mr.ondataavailable = function (e) {
        if (e.data && e.data.size > 0) self._recChunks.push(e.data);
      };
      mr.onstop = function () {
        stream.getTracks().forEach(function (t) { t.stop(); });
        self._stopMicUI();
        var blob = new Blob(self._recChunks, { type: mr.mimeType || "audio/webm" });
        var duration = Math.round((Date.now() - self._recStartTime) / 1000);
        var url = URL.createObjectURL(blob);
        self._addVoiceNoteBubble(url, duration);
        self._mediaRecorder = null;
        self._recChunks = [];
      };
      mr.start();
      self._micActive = true;
      self._micBtn.classList.add("recording");
      self._micBtn.innerHTML = I.micoff;
      self._micBtn.setAttribute("aria-label", self._t("stop_recording"));
      self._startRecIndicator();
    }).catch(function (err) {
      console.warn("[SynkoraWidget] getUserMedia error:", err && err.name, err && err.message);
      self._showMicBlocked();
    });
  };

  Widget.prototype._stopVoiceNote = function () {
    if (this._mediaRecorder && this._mediaRecorder.state !== "inactive") {
      this._mediaRecorder.stop();
    }
  };

  Widget.prototype._addVoiceNoteBubble = function (url, durationSecs) {
    var self = this;
    var bubble = this._row("user");
    var m = Math.floor(durationSecs / 60);
    var s = durationSecs % 60;
    var label = this._t("voice_note", { time: m + ":" + (s < 10 ? "0" : "") + s });
    var wrapper = document.createElement("div");
    wrapper.className = "snkr-audio-msg";
    var audio = document.createElement("audio");
    audio.controls = true;
    audio.src = url;
    var lbl = document.createElement("span");
    lbl.className = "snkr-audio-label";
    lbl.textContent = label;
    wrapper.appendChild(audio);
    wrapper.appendChild(lbl);
    bubble.appendChild(wrapper);
    bubble._snkrRaw = { text: label, fmt: "text" };
    this._scroll();
    // Also send transcription prompt to agent
    self._sendVoiceNoteToAgent(label);
  };

  Widget.prototype._sendVoiceNoteToAgent = function (label) {
    // Send a text proxy to the agent so the conversation continues
    var self = this;
    this._typingEl = this._typing();
    this._busy(true);
    this._agentText = "";
    this._agentBubble = null;
    this._toolsUsed = 0;
    streamFetch(this.apiUrl + "/widgets/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Widget-API-Key": this.apiKey },
      body: JSON.stringify({
        message: "[" + label + "]",
        language: this._localeTag,
        session_id: this.sessionId,
        conversation_id: this.conversationId || undefined,
        user: this._user || undefined,
        user_hash: this._userHash || undefined,
        identity_token: this._identityToken || undefined,
        session_token: this._sessionToken || undefined,
      }),
    }).then(function (res) {
      if (!res.ok || !res.body) { self._finish(); return; }
      var reader = res.body.getReader();
      var dec = new TextDecoder();
      var buf = "";
      function pump() {
        return reader.read().then(function (r) {
          if (r.done) { self._finish(); return; }
          buf += dec.decode(r.value, { stream: true });
          var parts = buf.split("\n\n"); buf = parts.pop();
          parts.forEach(function (p) {
            var line = p.replace(/^data:\s*/, "");
            if (!line) return;
            try { self._processEvent(JSON.parse(line)); } catch (_) {}
          });
          return pump();
        });
      }
      return pump();
    }).catch(function () { self._finish(); });
  };

  // ── Load config ───────────────────────────────────────────────────────────────

  // ── Feature 1: Sherlock — animated investigation steps ───────────────────────

  Widget.prototype._sherlockStep = function (toolName, status, description, durationMs) {
    // Only show during active streaming
    if (!this.streaming) return;

    if (status === "started") {
      // Create the sherlock container on first tool call
      if (!this._sherlockEl) {
        var panel = document.createElement("div");
        panel.className = "snkr-sherlock";
        var hdr = document.createElement("div");
        hdr.className = "snkr-sherlock-hdr";
        hdr.textContent = this._t("investigating");
        panel.appendChild(hdr);
        // Insert before typing indicator row, or at end of messages
        // _typingEl is already the .snkr-row wrapper returned by _typing()
        if (this._typingEl && this._typingEl.parentNode === this._messages) {
          this._messages.insertBefore(panel, this._typingEl);
        } else {
          this._messages.appendChild(panel);
        }
        this._sherlockEl    = panel;
        this._sherlockSteps = {};
      }
      var step = document.createElement("div");
      step.className = "snkr-sherlock-step";
      var dot = document.createElement("span");
      dot.className = "snkr-sherlock-dot";
      var label = document.createElement("span");
      label.textContent = description || this._t("using_tool", { tool: toolName.replace(/_/g, " ") });
      step.appendChild(dot);
      step.appendChild(label);
      this._sherlockEl.appendChild(step);
      this._sherlockSteps[toolName] = step;

    } else if (status === "completed" || status === "error") {
      var existing = this._sherlockSteps[toolName];
      if (existing) {
        existing.classList.add("done");
        var dotEl = existing.querySelector(".snkr-sherlock-dot");
        if (dotEl) dotEl.style.animation = "none";
        var spanEl = existing.querySelector("span:last-child");
        if (spanEl) spanEl.innerHTML = I.check + "&nbsp;" + esc(spanEl.textContent);
        if (durationMs) {
          var ms = document.createElement("span");
          ms.className = "snkr-sherlock-ms";
          ms.textContent = durationMs + "ms";
          existing.appendChild(ms);
        }
      }
    }
    this._scroll();
  };

  // ── Feature 4: Ambient page intelligence ──────────────────────────────────────

  Widget.prototype._setupAmbient = function () {
    var self = this;
    var cfg  = this._cfg;
    // Don't fire if widget is already open or ambient is explicitly disabled
    if (this._isOpen) return;

    // Trigger 1: time on page (60s)
    if (!this._ambientFired.time) {
      setTimeout(function () {
        if (!self._isOpen && !self._ambientFired.time) {
          self._ambientFired.time = true;
          self._probeUser(self._t("probe_time"));
        }
      }, 60000);
    }

    // Trigger 2: scroll depth (75% of page)
    if (!this._ambientFired.scroll) {
      var onScroll = function () {
        var pct = (window.scrollY + window.innerHeight) / document.documentElement.scrollHeight;
        if (pct >= 0.75 && !self._isOpen && !self._ambientFired.scroll) {
          self._ambientFired.scroll = true;
          window.removeEventListener("scroll", onScroll);
          self._probeUser(self._t("probe_scroll"));
        }
      };
      window.addEventListener("scroll", onScroll, { passive: true });
    }

    // Trigger 3: form abandonment (filled an input, then left without submitting)
    if (!this._ambientFired.form) {
      var focusedInput = null;
      var onFocusIn = function (e) {
        if (e.target && (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA") && !e.target.closest("#snkr-" + self.widgetId)) {
          focusedInput = e.target;
        }
      };
      var onFocusOut = function (e) {
        if (focusedInput && e.target === focusedInput && focusedInput.value && !self._ambientFired.form) {
          // Give a 3s grace period — if they submit, no probe
          setTimeout(function () {
            if (!self._isOpen && !self._ambientFired.form && focusedInput && focusedInput.value) {
              self._ambientFired.form = true;
              self._probeUser(self._t("probe_form"));
              document.removeEventListener("focusin", onFocusIn);
              document.removeEventListener("focusout", onFocusOut);
            }
          }, 3000);
        }
      };
      document.addEventListener("focusin", onFocusIn);
      document.addEventListener("focusout", onFocusOut);
    }
  };

  Widget.prototype._probeUser = function (msg) {
    if (this._isOpen || !this._probe) return;
    this._probe.textContent = msg;
    this._probe.classList.add("show");
    // Auto-hide after 8s
    var self = this;
    setTimeout(function () { self._probe.classList.remove("show"); }, 8000);
  };

  // ── Feature 3: Knowledge Pioneer ─────────────────────────────────────────────

  Widget.prototype._checkPioneer = function () {
    try {
      var raw = localStorage.getItem(this._pioneerKey);
      if (!raw) return;
      var data = JSON.parse(raw);
      // Only show if stored within last 7 days and not already dismissed
      var age = Date.now() - (data.ts || 0);
      if (age > 7 * 24 * 60 * 60 * 1000) { localStorage.removeItem(this._pioneerKey); return; }

      // Show pioneer banner in home body
      if (this._shadow.getElementById("snkr-pioneer-banner")) return; // already shown
      var self = this;
      var banner = document.createElement("div");
      banner.id = "snkr-pioneer-banner";
      banner.className = "snkr-pioneer";
      banner.innerHTML =
        '<span class="snkr-pioneer-icon">🔭</span>' +
        '<div class="snkr-pioneer-body">' +
          '<strong>' + esc(self._t("pioneer_title")) + '</strong>' +
          esc(self._t(data.toolsUsed === 1 ? "pioneer_body_one" : "pioneer_body_many", { n: data.toolsUsed })) +
        '</div>' +
        '<button class="snkr-pioneer-close" aria-label="' + esc(self._t("dismiss")) + '">&times;</button>';
      banner.querySelector(".snkr-pioneer-close").addEventListener("click", function (e) {
        e.stopPropagation();
        banner.parentNode && banner.parentNode.removeChild(banner);
        try { localStorage.removeItem(self._pioneerKey); } catch (_) {}
      });
      // Prepend to home body
      var homeBody = this._shadow.getElementById("snkr-home-body");
      if (homeBody && homeBody.firstChild) {
        homeBody.insertBefore(banner, homeBody.firstChild);
      } else if (homeBody) {
        homeBody.appendChild(banner);
      }
    } catch (_) {}
  };

  // Text in the widget's language: Widget.prototype._t("send"), _t("minutes_ago", { n: 5 }).
  Widget.prototype._t = function (key, vars) {
    var text = this._strings[key];
    return fmt(text === undefined ? key : text, vars);
  };

  // "5m ago" / "vor 5 Min." from a timestamp in ms.
  Widget.prototype._ago = function (timestamp) {
    var age = Date.now() - (timestamp || 0);
    return age < 60000 ? this._t("just_now")
      : age < 3600000 ? this._t("minutes_ago", { n: Math.floor(age / 60000) })
      : age < 86400000 ? this._t("hours_ago", { n: Math.floor(age / 3600000) })
      : this._t("days_ago", { n: Math.floor(age / 86400000) });
  };

  // "Powered by Acme" -> "Powered by <a>Acme</a>" in the widget's language (or English).
  Widget.prototype._brandLink = function (text, url) {
    url = safeHttpUrl(url);
    if (!url) return esc(text);
    var prefixes = [this._t("powered_by_prefix"), "Powered by "];
    for (var i = 0; i < prefixes.length; i++) {
      var prefix = prefixes[i];
      if (prefix && text.indexOf(prefix) === 0 && text.length > prefix.length) {
        return esc(prefix) + '<a href="' + esc(url) + '" target="_blank" rel="noopener">' +
          esc(text.slice(prefix.length)) + '</a>';
      }
    }
    return esc(text);
  };

  Widget.prototype._loadConfig = function () {
    var self = this;
    fetch(this.apiUrl + "/widgets/config?lang=" + encodeURIComponent(this._localeTag), {
      headers: this._authHeaders(),
    })
      .then(function (res) { return res.ok ? res.json() : null; })
      .then(function (data) {
        if (!data) { self._applyConfig({}); return; }
        var theme = data.theme || {};
        self._applyConfig({
          agentName:         data.agent_name || "",
          agentAvatar:       data.agent_avatar || "",
          agentDescription:  data.agent_description || "",
          welcomeMessage:    theme.welcome_message || "",
          placeholder:       theme.placeholder || "",
          primaryColor:      theme.primary_color || "",
          suggestions:       data.suggestion_prompts || [],
          privacyPolicyUrl:  theme.privacy_policy_url || "",
          privacyPolicyText: theme.privacy_policy_text || "",
          // branding_text can be a string OR false (to hide the bar entirely)
          brandingText:      theme.branding_text !== undefined ? theme.branding_text : undefined,
          brandingUrl:       theme.branding_url  || "",
          layout:            theme.layout || "classic",
          launcher:          theme.launcher || "bubble",
          assistant: {
            name:         theme.assistant_name || theme.title || "",
            badge:        theme.badge || "",
            greeting:     theme.greeting || "",
            subtitle:     theme.subtitle || "",
            disclaimer:   theme.disclaimer || "",
            accentColors: Array.isArray(theme.accent_colors) ? theme.accent_colors : [],
            categories:   Array.isArray(theme.categories) ? theme.categories : [],
          },
        });
      })
      .catch(function () { self._applyConfig({}); });
  };

  Widget.prototype._applyConfig = function (c) {
    var self = this;
    var cfg = this._cfg;
    cfg.agentName         = c.agentName         || self._t("default_agent_name");
    cfg.agentAvatar       = c.agentAvatar       || "";
    cfg.agentDescription  = c.agentDescription  || "";
    cfg.welcomeMessage    = c.welcomeMessage    || (self._t("greeting") + "\n" + self._t("greeting_sub"));
    cfg.placeholder       = c.placeholder       || self._t("message_placeholder");
    cfg.primaryColor      = c.primaryColor      || "#79dfbc";
    cfg.suggestions       = Array.isArray(c.suggestions) ? c.suggestions : [];
    if (c.privacyPolicyUrl)  cfg.privacyPolicyUrl  = c.privacyPolicyUrl;
    if (c.privacyPolicyText) cfg.privacyPolicyText = c.privacyPolicyText;
    // Branding: server value overrides JS init value when present
    if (c.brandingText !== undefined) cfg.brandingText = c.brandingText;
    if (c.brandingUrl)               cfg.brandingUrl  = c.brandingUrl;
    // Update both branding elements now that we have config
    var self = this;
    ["snkr-branding", "snkr-home-branding"].forEach(function (id) {
      var el = self._shadow.getElementById(id);
      if (!el) return;
      if (cfg.brandingText === false) {
        el.innerHTML = "";
      } else {
        var bText = cfg.brandingText || self._t("powered_by_ai");
        el.innerHTML = self._brandLink(bText, cfg.brandingUrl);
      }
    });

    var color = cfg.primaryColor;
    this._host.style.setProperty("--snkr-c",   color);
    this._host.style.setProperty("--snkr-cd",  darkenHex(color, 50));
    this._host.style.setProperty("--snkr-rgb", hexToRgb(color));
    this._host.style.setProperty("--snkr-fg",  luminance(color) > 0.4 ? "#0F172A" : "#fff");

    // Update chat header avatar + name
    var nameEl   = this._shadow.getElementById("snkr-hdr-name");
    var avatarEl = this._shadow.getElementById("snkr-avatar");
    if (nameEl) nameEl.textContent = cfg.agentName;
    if (avatarEl) {
      avatarEl.innerHTML = cfg.agentAvatar
        ? '<img src="' + esc(cfg.agentAvatar) + '" alt="' + esc(cfg.agentName) + '">'
        : cfg.agentName.charAt(0).toUpperCase();
    }

    // Update home screen avatar + greeting
    var homeAvatarEl   = this._shadow.getElementById("snkr-home-avatar");
    var homeGreetingEl = this._shadow.getElementById("snkr-home-greeting");
    if (homeAvatarEl) {
      homeAvatarEl.innerHTML = cfg.agentAvatar
        ? '<img src="' + esc(cfg.agentAvatar) + '" alt="' + esc(cfg.agentName) + '">'
        : cfg.agentName.charAt(0).toUpperCase();
    }
    if (homeGreetingEl) {
      var parts = cfg.welcomeMessage.split("\n");
      homeGreetingEl.innerHTML =
        esc(parts[0]) +
        (parts[1] ? '<span class="snkr-greeting-sub">' + esc(parts[1]) + '</span>' : '');
    }

    this._input.placeholder = cfg.placeholder;
    if (this._loading) this._loading.style.display = "none";
    this._messages.style.display = "flex";
    this._buildHomeSuggestions();
    if (!this._launcherOverride) {
      this._launcher = c.launcher === "none" ? "none" : "bubble";
      this._applyLauncher();
    }
    if (c.layout === "assistant") this._setupAssistant(c.assistant || {});
    // Settings are in (or failed to load): draw the layout they chose
    this._host.classList.remove("snkr-pending");
    // Feature 4: start ambient page observers after config loaded
    this._setupAmbient();
  };

  Widget.prototype._buildHomeSuggestions = function () {
    var self = this;
    var cfg = this._cfg;

    // Remove old suggestions section if any
    var old = this._shadow.getElementById("snkr-suggestions-section");
    if (old) old.parentNode.removeChild(old);

    if (!cfg.suggestions || cfg.suggestions.length === 0) return;

    var grid = document.createElement("div");
    grid.id = "snkr-suggestions-section";
    grid.className = "snkr-suggestions-grid";

    cfg.suggestions.forEach(function (s) {
      var title  = s.title  || (typeof s === "string" ? s : "");
      var prompt = s.prompt || s.title || (typeof s === "string" ? s : "");
      var desc   = s.description || "";
      var icon   = s.icon   || "";
      if (!title && !prompt) return;

      var chip = document.createElement("button");
      chip.className = "snkr-home-chip";
      chip.innerHTML =
        (icon ? '<div class="snkr-chip-icon">' + esc(icon) + '</div>' : '') +
        '<div class="snkr-chip-title">' + esc(title || prompt) + '</div>' +
        (desc ? '<div class="snkr-chip-desc">' + esc(desc) + '</div>' : '');

      chip.addEventListener("click", function (e) {
        e.stopPropagation();
        self._input.value = prompt;
        self._showChat();
        self._send();
      });
      grid.appendChild(chip);
    });

    // Insert after the start button
    var startBtn = this._shadow.getElementById("snkr-start-btn");
    if (startBtn && startBtn.parentNode) {
      startBtn.parentNode.insertBefore(grid, startBtn.nextSibling);
    }
  };

  // ── Assistant layout ──────────────────────────────────────────────────────────
  // Chosen by the widget's theme `layout: "assistant"`. It reuses the chat screen
  // (sending, streaming, approvals, handoff, history) and changes how it looks:
  // a greeting with starter questions by category, step-by-step answers, and
  // buttons made from links in the answer:
  //   [Open Fleets](/fleets)          on a line of its own  → an action button
  //   - [How do I add vehicles?](#ask)                       → a suggested question

  var AI_ACCENTS = ["#2ea8ff", "#6d6bf6", "#c44fe0", "#f0569a", "#ff9a4d"];
  var AI_ICON_PATHS = {
    settings: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06A1.65 1.65 0 0 0 4.68 15a1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06A1.65 1.65 0 0 0 9 4.68a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06A1.65 1.65 0 0 0 19.4 9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>',
    search: '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
    chart: '<path d="M3 3v18h18"/><path d="M18 17V9"/><path d="M13 17V5"/><path d="M8 17v-3"/>',
    building: '<rect x="4" y="2" width="16" height="20" rx="2"/><path d="M9 22v-4h6v4"/><path d="M8 6h.01M12 6h.01M16 6h.01M8 10h.01M12 10h.01M16 10h.01M8 14h.01M12 14h.01M16 14h.01"/>',
    car: '<path d="M5 17h14v-5l-2-5H7l-2 5v5z"/><path d="M5 12h14"/><circle cx="7.5" cy="17.5" r="1.5"/><circle cx="16.5" cy="17.5" r="1.5"/>',
    coins: '<circle cx="8" cy="8" r="6"/><path d="M18.09 10.37A6 6 0 1 1 10.34 18"/><path d="M7 6h1v4"/>',
    pin: '<path d="M20 10c0 6-8 12-8 12s-8-6-8-12a8 8 0 0 1 16 0Z"/><circle cx="12" cy="10" r="3"/>',
    users: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>',
    user: '<path d="M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>',
    wallet: '<path d="M19 7V4a1 1 0 0 0-1-1H5a2 2 0 0 0 0 4h15a1 1 0 0 1 1 1v4h-3a2 2 0 0 0 0 4h3a1 1 0 0 0 1-1v-2"/><path d="M3 5v14a2 2 0 0 0 2 2h15a1 1 0 0 0 1-1v-4"/>',
    navigation: '<polygon points="3 11 22 2 13 21 11 13 3 11"/>',
    map: '<polygon points="3 6 9 3 15 6 21 3 21 18 15 21 9 18 3 21"/><path d="M9 3v15M15 6v15"/>',
    help: '<circle cx="12" cy="12" r="10"/><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"/><path d="M12 17h.01"/>',
  };
  var AI_ICON_ALIASES = {
    setup: "settings", find: "search", analyze: "chart", fleet: "building", vehicle: "car",
    pricing: "coins", team: "users", payment: "wallet",
  };
  var AI_CHEVRON = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m9 18 6-6-6-6"/></svg>';
  var _aiMarkSeq = 0;

  // An icon by name, or a short text icon (an emoji); anything else is left out.
  function aiIcon(name) {
    var key = String(name || "").trim().toLowerCase();
    var path = AI_ICON_PATHS[AI_ICON_ALIASES[key] || key];
    if (path) {
      return '<span class="snkr-ai-ic"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + path + '</svg></span>';
    }
    var text = String(name || "").trim();
    return text && Array.from(text).length <= 2 ? '<span class="snkr-ai-ic" aria-hidden="true">' + esc(text) + '</span>' : "";
  }

  // The assistant's mark: petals in the accent gradient around a white sparkle.
  Widget.prototype._mark = function () {
    var a = this._assistant;
    var colors = (a && a.accents) || AI_ACCENTS;
    var id = "snkr-ai-g" + (++_aiMarkSeq);
    var stops = colors.map(function (c, i) {
      return '<stop offset="' + (i / (colors.length - 1)) + '" stop-color="' + c + '"/>';
    }).join("");
    var petals = [[12, 6.96], [16.79, 10.44], [14.96, 16.08], [9.04, 16.08], [7.21, 10.44], [12, 12]]
      .map(function (p) { return '<circle cx="' + p[0] + '" cy="' + p[1] + '" r="6"/>'; }).join("");
    return '<svg viewBox="0 0 24 24" aria-hidden="true"><defs><linearGradient id="' + id + '" x1="0" y1="0" x2="1" y2="1">' +
      stops + '</linearGradient></defs><g fill="url(#' + id + ')">' + petals + '</g>' +
      '<path fill="#fff" d="M12 7.7Q12.6 11.4 16.3 12Q12.6 12.6 12 16.3Q11.4 12.6 7.7 12Q11.4 11.4 12 7.7Z"/></svg>';
  };

  Widget.prototype._setupAssistant = function (a) {
    var self = this;
    var sh = this._shadow;
    var accents = (a.accentColors || []).filter(function (c) { return /^#[0-9a-f]{6}$/i.test(c); });
    if (accents.length < 2) accents = AI_ACCENTS;
    this._assistant = {
      name: a.name || this._t("ai_title"),
      badge: a.badge || "",
      greeting: a.greeting || "",
      subtitle: a.subtitle || "",
      accents: accents,
      categories: (a.categories || []).filter(function (c) { return c && c.id && c.label; }),
      active: null,
      // topics the user has switched from how they come (a chip hidden, a "more" one pinned), in this browser
      switched: readList("snkr-topics:" + this.widgetId),
    };
    this._panel.classList.add("snkr-assistant");
    this._host.style.setProperty("--snkr-ai-grad", "linear-gradient(135deg," + accents.join(",") + ")");
    this._host.style.setProperty("--snkr-ai-line", "linear-gradient(90deg," + accents.join(",") + ")");
    this._host.style.setProperty("--snkr-ai-2", accents[1]);
    // charts take the same accents: the first series as a gradient bar, the others one accent each
    this._host.style.setProperty("--snkr-chart-edge", "linear-gradient(180deg," + accents.join(",") + ")");
    this._host.style.setProperty("--snkr-chart-b1", "linear-gradient(180deg," + accents[1] + "," + accents[0] + ")");
    [1, 3, 0, 4].forEach(function (accent, order) {
      self._host.style.setProperty("--snkr-chart-c" + (order + 1), accents[accent % accents.length]);
    });

    // Header: mark, name, badge, then new chat, widen and close
    sh.getElementById("snkr-avatar").innerHTML = this._mark();
    sh.getElementById("snkr-hdr-name").textContent = this._assistant.name;
    var badge = sh.getElementById("snkr-hdr-status");
    badge.textContent = this._assistant.badge;
    badge.style.display = this._assistant.badge ? "" : "none";
    if (!sh.getElementById("snkr-ai-new")) {
      var close = sh.getElementById("snkr-close");
      var newBtn = document.createElement("button");
      newBtn.id = "snkr-ai-new";
      newBtn.className = "snkr-ai-hdr-btn";
      newBtn.title = this._t("new_chat");
      newBtn.setAttribute("aria-label", this._t("new_chat"));
      newBtn.innerHTML = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg>';
      newBtn.addEventListener("click", function (e) { e.stopPropagation(); if (!self.streaming) self._newChat(); });
      var wideBtn = document.createElement("button");
      wideBtn.id = "snkr-ai-wide";
      wideBtn.className = "snkr-ai-hdr-btn";
      wideBtn.innerHTML = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2"/><path d="M15 3v18"/></svg>';
      var labelWide = function () {
        var label = self._t(self._expanded ? "ai_narrow" : "ai_widen");
        wideBtn.title = label;
        wideBtn.setAttribute("aria-label", label);
      };
      labelWide();
      wideBtn.addEventListener("click", function (e) {
        e.stopPropagation();
        if (self._container) {
          // the host page sizes an embedded panel
          self._expanded = !self._expanded;
          try { self._onExpandChange(self._expanded); } catch (err) { console.error("[SynkoraWidget] onExpandChange", err); }
        } else {
          self._toggleExpand();
        }
        labelWide();
      });
      if (this._container && !this._onExpandChange) wideBtn.hidden = true;
      if (this._user && this._user.id) {
        var histBtn = document.createElement("button");
        histBtn.id = "snkr-ai-hist";
        histBtn.className = "snkr-ai-hdr-btn";
        histBtn.title = this._t("recent_chats");
        histBtn.setAttribute("aria-label", this._t("recent_chats"));
        histBtn.innerHTML = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/><path d="M12 7v5l3 2"/></svg>';
        histBtn.addEventListener("click", function (e) { e.stopPropagation(); if (!self.streaming) self._openServerHistory(); });
        close.parentNode.insertBefore(histBtn, close);
      }
      close.parentNode.insertBefore(newBtn, close);
      close.parentNode.insertBefore(wideBtn, close);
    }

    // Welcome (above the messages), categories (above the composer), disclaimer (below it)
    if (!this._aiWelcome) {
      this._aiWelcome = document.createElement("div");
      this._aiWelcome.id = "snkr-ai-welcome";
      this._body.insertBefore(this._aiWelcome, this._messages);
      this._aiCtx = document.createElement("div");
      this._aiCtx.id = "snkr-ai-ctx";
      var inputBox = sh.getElementById("snkr-input-box");
      inputBox.parentNode.insertBefore(this._aiCtx, inputBox);
      // the menu of topics closes on a press anywhere else, in the panel or on the page
      document.addEventListener("click", function (e) {
        if (!self._aiMenuOpen) return;
        var inside = (e.composedPath ? e.composedPath() : [e.target]).some(function (n) {
          return n.classList && n.classList.contains("snkr-ai-topics");
        });
        if (!inside) { self._aiMenuOpen = false; self._renderTopics(); }
      });
      // Under the composer: how much of the plan is used (when this user may see it), then the disclaimer
      var foot = document.createElement("div");
      foot.id = "snkr-ai-foot";
      this._aiUsage = this._buildUsage();
      this._aiDisclaimer = document.createElement("p");
      this._aiDisclaimer.id = "snkr-ai-disclaimer";
      foot.appendChild(this._aiUsage);
      foot.appendChild(this._aiDisclaimer);
      inputBox.parentNode.appendChild(foot);
    }
    this._aiDisclaimer.textContent = a.disclaimer || "";
    this._renderWelcome();
    this._syncContextBar();
    this._loadUsage();
    if (this._isOpen) this._showChat();
  };

  // ── Usage ─────────────────────────────────────────────────────────────────────
  // A widget's users are normally told nothing about the workspace's plan. The host can let some of them
  // (an account owner, say) see how much of it is used, by adding "view_usage": true to that user's signed
  // identity token. The server checks the claim; reading it here only saves asking when the answer is no.

  Widget.prototype._seesUsage = function () {
    if (!this._assistant || !this._user || !this._identityToken) return false;
    try {
      var part = String(this._identityToken).split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
      while (part.length % 4) part += "=";
      return JSON.parse(atob(part)).view_usage === true;
    } catch (_) {
      return false;
    }
  };

  Widget.prototype._upgradeButton = function () {
    var self = this;
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "snkr-ai-upgrade";
    btn.innerHTML = "<span></span>" +
      '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m9 18 6-6-6-6"/></svg>';
    btn.querySelector("span").textContent = this._t("usage_upgrade");
    btn.hidden = !this._onUpgrade;
    btn.addEventListener("click", function (e) {
      e.stopPropagation();
      self._toggleUsage(false);
      try { self._onUpgrade(); } catch (err) { console.error("[SynkoraWidget] onUpgrade", err); }
    });
    return btn;
  };

  Widget.prototype._buildUsage = function () {
    var self = this;
    var wrap = document.createElement("span");
    wrap.className = "snkr-ai-usage";
    wrap.hidden = true;
    wrap.innerHTML =
      '<button type="button" class="snkr-ai-usage-btn" aria-haspopup="dialog" aria-expanded="false">' +
        '<svg class="snkr-ai-ring" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">' +
          '<circle class="snkr-ai-ring-track" cx="8" cy="8" r="7"/><circle class="snkr-ai-ring-fill" cx="8" cy="8" r="7"/>' +
        "</svg><span></span>" +
      "</button>" +
      '<div class="snkr-ai-usage-pop" role="dialog" hidden>' +
        '<div class="snkr-ai-usage-head"><strong></strong></div>' +
        '<div class="snkr-ai-usage-pct"></div>' +
        '<div class="snkr-ai-usage-left"></div>' +
        '<div class="snkr-ai-usage-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100"><i></i></div>' +
        '<div class="snkr-ai-usage-renew"><span></span><strong></strong></div>' +
      "</div>";
    wrap.querySelector(".snkr-ai-usage-head strong").textContent = this._t("usage_title");
    wrap.querySelector(".snkr-ai-usage-pop").setAttribute("aria-label", this._t("usage_title"));
    wrap.querySelector(".snkr-ai-usage-renew span").textContent = this._t("usage_renews");
    wrap.querySelector(".snkr-ai-usage-head").appendChild(this._upgradeButton());
    wrap.querySelector(".snkr-ai-usage-btn").addEventListener("click", function (e) {
      e.stopPropagation();
      self._toggleUsage(wrap.querySelector(".snkr-ai-usage-pop").hidden);
    });
    // the details close on a press anywhere else, in the panel or on the page, and on Escape
    document.addEventListener("click", function (e) {
      if (wrap.querySelector(".snkr-ai-usage-pop").hidden) return;
      var inside = (e.composedPath ? e.composedPath() : [e.target]).indexOf(wrap) !== -1;
      if (!inside) self._toggleUsage(false);
    });
    wrap.addEventListener("keydown", function (e) {
      if (e.key !== "Escape" || wrap.querySelector(".snkr-ai-usage-pop").hidden) return;
      e.stopPropagation();
      self._toggleUsage(false);
      wrap.querySelector(".snkr-ai-usage-btn").focus();
    });
    return wrap;
  };

  Widget.prototype._toggleUsage = function (open) {
    if (!this._aiUsage) return;
    this._aiUsage.querySelector(".snkr-ai-usage-pop").hidden = !open;
    this._aiUsage.querySelector(".snkr-ai-usage-btn").setAttribute("aria-expanded", open ? "true" : "false");
    // opened: show the numbers as they are now
    if (open) this._loadUsage();
  };

  // Ask the server how much is used and show it; nothing is shown to a user who may not see it.
  Widget.prototype._loadUsage = function () {
    var self = this;
    if (!this._aiUsage) return;
    if (!this._seesUsage()) { this._usage = null; this._renderUsage(); return; }
    var asked = (this._usageAsked = (this._usageAsked || 0) + 1);
    fetch(this.apiUrl + "/widgets/usage", { headers: this._authHeaders() })
      .then(function (res) { return res.ok ? res.json() : null; })
      .then(function (data) {
        if (asked !== self._usageAsked) return; // a newer answer is on its way
        var u = data && data.usage;
        self._usage = u && u.limit > 0 ? u : null;
        self._renderUsage();
      })
      .catch(function () { /* keep what is shown */ });
  };

  Widget.prototype._renderUsage = function () {
    var el = this._aiUsage;
    var u = this._usage;
    if (!el) return;
    el.hidden = !u;
    if (!u) { this._toggleUsage(false); return; }
    var used = Math.max(0, Math.min(u.used, u.limit));
    var remaining = Math.max(0, u.limit - used);
    // 100% only once nothing is left
    var percent = remaining ? Math.min(99, Math.round((used / u.limit) * 100)) : 100;
    var label = this._t("usage_used", { percent: percent });
    var round = 2 * Math.PI * 7;
    el.classList.toggle("is-out", !remaining);
    el.querySelector(".snkr-ai-usage-btn span").textContent = label;
    el.querySelector(".snkr-ai-ring-fill").setAttribute("stroke-dasharray", (round * percent / 100).toFixed(2) + " " + round.toFixed(2));
    el.querySelector(".snkr-ai-usage-pct").textContent = label;
    el.querySelector(".snkr-ai-usage-left").textContent = this._t("usage_remaining", {
      remaining: remaining.toLocaleString(this._localeTag),
      limit: Number(u.limit).toLocaleString(this._localeTag),
    });
    var bar = el.querySelector(".snkr-ai-usage-bar");
    bar.setAttribute("aria-valuenow", String(percent));
    bar.firstChild.style.width = percent + "%";
    var renews = u.renews_at ? new Date(u.renews_at) : null;
    var renewRow = el.querySelector(".snkr-ai-usage-renew");
    renewRow.hidden = !renews || isNaN(renews.getTime());
    if (!renewRow.hidden) {
      renewRow.querySelector("strong").textContent = renews.toLocaleDateString(this._localeTag, { day: "numeric", month: "short" });
    }
  };

  // The plan is used up: say so in the conversation, in place of the answer, with the way to upgrade.
  Widget.prototype._outOfCredit = function () {
    if (this._typingEl) { this._remove(this._typingEl); this._typingEl = null; }
    var bubble = this._agentBubble || this._addAgent();
    this._agentBubble = null;
    this._agentText = "";
    bubble._snkrRaw = null;
    bubble.classList.remove("streaming");
    bubble.classList.add("snkr-ai-done", "snkr-ai-arrive");
    bubble.innerHTML = '<div class="snkr-ai-out" role="status"><strong></strong><p></p></div>';
    bubble.querySelector("strong").textContent = this._t("usage_out_title");
    bubble.querySelector("p").textContent = this._t("usage_out_text");
    bubble.firstChild.appendChild(this._upgradeButton());
    this._scroll();
  };

  // What the agent is doing right now (searching, using a tool), shown under its mark while
  // the answer is on its way. A step with a key finishes when that tool reports back; a
  // plain status finishes when the next step starts.
  Widget.prototype._aiStep = function (label, key, done, failed) {
    if (!this.streaming) return;
    label = String(label || "").replace(/^[^\p{L}\p{N}]+/u, "").replace(/\.{3}$/, "…").trim();
    var steps = this._aiStepEls || (this._aiStepEls = {});
    if (done) {
      if (key && steps[key]) steps[key].classList.add(failed ? "failed" : "done");
      return;
    }
    if (!label) return;
    var list = this._aiStepsEl;
    if (!list) {
      list = document.createElement("div");
      list.className = "snkr-ai-steps";
      list.setAttribute("role", "status");
      var inner = this._typingEl && this._typingEl.querySelector(".snkr-row-inner");
      if (inner) inner.appendChild(list);
      else if (this._agentBubble) this._aiStepsAbove(this._agentBubble, list);
      else return;
      this._aiStepsEl = list;
    }
    // The same thing again (e.g. two tool searches in a row) stays one step
    var last = list.lastElementChild;
    if (last && last.textContent === label) {
      if (key) steps[key] = last;
      last.classList.remove("done");
      return;
    }
    Array.prototype.slice.call(list.querySelectorAll(".snkr-ai-step:not([data-key])")).forEach(function (el) {
      el.classList.add("done");
    });
    var step = document.createElement("div");
    step.className = "snkr-ai-step";
    if (key) step.setAttribute("data-key", key);
    step.innerHTML = '<i aria-hidden="true"></i><span>' + esc(label) + '</span>';
    list.appendChild(step);
    if (key) steps[key] = step;
    this._scroll();
  };

  // The steps sit above the answer, in a column beside the agent's mark
  Widget.prototype._aiStepsAbove = function (bubble, list) {
    var col = bubble.parentNode;
    if (!col.classList.contains("snkr-ai-col")) {
      col = document.createElement("div");
      col.className = "snkr-ai-col";
      bubble.parentNode.insertBefore(col, bubble);
      col.appendChild(bubble);
    }
    if (list.parentNode !== col) col.insertBefore(list, bubble);
  };

  // When the run ends the steps stay, finished. More than one folds into a line that opens them again.
  Widget.prototype._aiStepsFinish = function (bubble) {
    var list = this._aiStepsEl;
    this._aiStepsEl = null;
    this._aiStepEls = {};
    if (!list) return;
    var steps = list.querySelectorAll(".snkr-ai-step");
    if (!steps.length || !bubble) {
      if (list.parentNode) list.parentNode.removeChild(list);
      return;
    }
    this._aiStepsAbove(bubble, list);
    list.removeAttribute("role");
    list.classList.add("finished");
    Array.prototype.forEach.call(steps, function (el) {
      if (!el.classList.contains("failed")) el.classList.add("done");
    });
    if (steps.length < 2) return;
    var toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "snkr-ai-steps-toggle";
    toggle.setAttribute("aria-expanded", "false");
    toggle.innerHTML = '<i aria-hidden="true"></i><span>' + esc(this._t("steps", { n: steps.length })) + "</span>";
    toggle.addEventListener("click", function () {
      var open = list.classList.toggle("open");
      toggle.setAttribute("aria-expanded", open ? "true" : "false");
    });
    list.insertBefore(toggle, list.firstChild);
  };

  // A tool call: a step of a confirmed plan ticks on the plan's card; anything else joins the live step list.
  // The step text is the agent's own description of the call (its step argument), else the tool's.
  Widget.prototype._aiToolStatus = function (evt) {
    var key = evt.tool_name || "tool";
    if (evt.status === "started") {
      if (this._plan && this._plan.start(evt.description, key)) return;
      this._aiStep(evt.description || key.replace(/_/g, " "), key, false);
    } else {
      var failed = evt.status === "error";
      if (this._plan && this._plan.finish(key, failed)) return;
      this._aiStep(null, key, true, failed);
    }
  };

  var SHIELD_ICON = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 22s8-3.5 8-10V5l-8-3-8 3v7c0 6.5 8 10 8 10z"/><path d="m9 12 2 2 4-4"/></svg>';
  var CHECK_ICON = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5"/></svg>';
  var X_ICON = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"/></svg>';
  var MESSAGE_ICON = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/><path d="M8 9h8M8 13h5"/></svg>';
  var AI_PIN = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 21s-7-6.1-7-11.5A7 7 0 0 1 19 9.5C19 14.9 12 21 12 21z"/><circle cx="12" cy="9.5" r="2.5"/></svg>';

  // The plan step a tool call carries out: the step number it starts with ("2. …"), or else the step that
  // shares most of its words with the call's description.
  function planStepFor(items, description) {
    var open = function (i) { return !i.done && !i.el.classList.contains("running"); };
    var numbered = /^\s*(\d+)[.):]\s*/.exec(String(description || ""));
    if (numbered) {
      var byNumber = items[parseInt(numbered[1], 10) - 1];
      if (byNumber && open(byNumber)) return byNumber;
    }
    var words = planWords(description);
    if (!words.length) return null;
    var best = null, bestScore = 0;
    items.forEach(function (i) {
      if (!open(i)) return;
      var stepWords = planWords(i.text);
      var shared = words.filter(function (w) { return stepWords.indexOf(w) !== -1; }).length;
      var score = shared / Math.min(words.length, stepWords.length || 1);
      if (score > bestScore) { best = i; bestScore = score; }
    });
    return bestScore >= 0.6 ? best : null;
  }

  function planWords(text) {
    return planKey(text).replace(/^\d+[.):]\s*/, "").split(/[^\p{L}\p{N}]+/u).filter(function (w) {
      return w.length > 2;
    }).map(function (w) { return w.replace(/(ing|ed|es|s)$/, ""); });
  }

  function planKey(text) {
    return String(text || "").replace(/[`*_]/g, "").replace(/\s+/g, " ").replace(/[.\s]+$/, "").trim().toLowerCase();
  }

  // The card for a change the agent wants to make: its title, the steps and the agent's confirm label.
  // Confirming sends "Confirmed: <title>" (no chat bubble) and the card then ticks each step off as the
  // tool call doing it finishes; cancelling sends "Cancelled: <title>". When the change sends a message, a
  // draft of it comes first, which the user can rewrite; the card quotes it and a confirmation carries it.
  Widget.prototype._planCard = function (plan) {
    var self = this;
    var title = String(plan.title || "");
    var stepsText = Array.isArray(plan.steps) ? plan.steps : [];
    var limit = parseInt(plan.message_limit, 10) || 0;
    var draft = typeof plan.message === "string" && plan.message.trim() ? this._draftCard(plan.message, limit) : null;
    var card = document.createElement("div");
    card.className = "snkr-ai-plan";
    card.innerHTML =
      '<div class="snkr-ai-plan-head"><span class="snkr-ai-plan-icon">' + SHIELD_ICON + '</span><strong></strong></div>' +
      '<p class="snkr-ai-plan-quote"></p>' +
      '<div class="snkr-ai-plan-bar" hidden role="progressbar" aria-valuemin="0"><i></i></div>' +
      '<ul class="snkr-ai-plan-steps"></ul>' +
      '<div class="snkr-ai-plan-actions"><button type="button" class="snkr-ai-plan-yes"></button>' +
      '<button type="button" class="snkr-ai-plan-no"></button></div>' +
      '<div class="snkr-ai-plan-foot" hidden></div>';
    card.querySelector("strong").textContent = title;
    var list = card.querySelector(".snkr-ai-plan-steps");
    var items = stepsText.map(function (text) {
      var li = document.createElement("li");
      li.className = "snkr-ai-plan-step";
      li.innerHTML = '<span class="snkr-ai-plan-mark" aria-hidden="true"></span><span class="snkr-ai-plan-text">' +
        inlineMd(String(text)) + '</span><span class="snkr-ai-plan-state"></span>';
      list.appendChild(li);
      return { text: planKey(text), el: li, done: false };
    });
    var bar = card.querySelector(".snkr-ai-plan-bar");
    var foot = card.querySelector(".snkr-ai-plan-foot");
    var yes = card.querySelector(".snkr-ai-plan-yes");
    var no = card.querySelector(".snkr-ai-plan-no");
    yes.textContent = String(plan.confirm_label || title);
    no.textContent = this._t("ai_cancel");
    var running = {};
    var quote = card.querySelector(".snkr-ai-plan-quote");
    bar.setAttribute("aria-valuemax", String(items.length));
    if (draft) {
      var sync = function () {
        var text = draft.text();
        quote.textContent = text;
        yes.disabled = !text.trim() || (limit > 0 && text.length > limit);
      };
      draft.onChange = sync;
      sync();
    }

    var setFoot = function (icon, text, finished) {
      foot.innerHTML = icon + "<span></span>";
      foot.querySelector("span").textContent = text;
      card.classList.toggle("is-finished", !!finished);
    };
    var progress = function () {
      var finished = items.filter(function (i) { return i.done; }).length;
      bar.querySelector("i").style.transform = "scaleX(" + (items.length ? finished / items.length : 0) + ")";
      bar.setAttribute("aria-valuenow", String(finished));
      if (finished >= items.length) setFoot(CHECK_ICON, self._t("ai_confirmed"), true);
      else setFoot("", self._t("ai_working", { n: finished + 1, total: items.length }), false);
    };
    var tracker = {
      start: function (description, key) {
        var match = planStepFor(items, description);
        if (!match) return false;
        match.el.classList.add("running");
        match.el.querySelector(".snkr-ai-plan-state").textContent = self._t("ai_step_running");
        running[key] = match;
        return true;
      },
      // the run that carried the plan out is over
      end: function () { setFoot(CHECK_ICON, self._t("ai_confirmed"), true); },
      finish: function (key, failed) {
        var item = running[key];
        if (!item) return false;
        delete running[key];
        item.done = true;
        item.el.classList.remove("running");
        item.el.classList.add(failed ? "failed" : "done");
        item.el.querySelector(".snkr-ai-plan-mark").innerHTML = failed ? "" : CHECK_ICON;
        item.el.querySelector(".snkr-ai-plan-state").textContent = self._t(failed ? "ai_step_failed" : "ai_step_done");
        progress();
        return true;
      },
    };

    var answer = function (confirmed) {
      if (self.streaming || (confirmed && yes.disabled)) return;
      card.classList.add(confirmed ? "is-confirmed" : "is-cancelled");
      card.querySelector(".snkr-ai-plan-actions").remove();
      foot.hidden = false;
      var message = draft ? draft.lock(confirmed) : "";
      if (confirmed) {
        bar.hidden = false;
        progress();
      } else {
        setFoot(X_ICON, self._t("ai_cancelled"), false);
      }
      self._quietSend = true;
      self._ask((confirmed ? "Confirmed: " : "Cancelled: ") + title + (confirmed && message ? "\n\nMessage:\n" + message : ""));
      if (confirmed) self._plan = tracker;
    };
    yes.addEventListener("click", function (e) { e.stopPropagation(); answer(true); });
    no.addEventListener("click", function (e) { e.stopPropagation(); answer(false); });
    if (!draft) return card;
    var group = document.createElement("div");
    group.className = "snkr-ai-plan-group";
    group.appendChild(draft.el);
    group.appendChild(card);
    return group;
  };

  // A message the agent drafted: the user can rewrite it until the change is confirmed or cancelled.
  Widget.prototype._draftCard = function (text, limit) {
    var el = document.createElement("div");
    el.className = "snkr-ai-draft";
    el.innerHTML =
      '<div class="snkr-ai-draft-head"><span>' + MESSAGE_ICON + '<span></span></span><span class="snkr-ai-draft-count"></span></div>' +
      '<textarea class="snkr-ai-draft-text" rows="3"></textarea>' +
      '<p class="snkr-ai-draft-hint"></p>';
    el.querySelector(".snkr-ai-draft-head span span").textContent = this._t("ai_message");
    var area = el.querySelector("textarea");
    var count = el.querySelector(".snkr-ai-draft-count");
    var hint = el.querySelector(".snkr-ai-draft-hint");
    area.value = text.trim();
    area.setAttribute("aria-label", this._t("ai_message"));
    if (limit > 0) area.maxLength = limit;
    hint.textContent = this._t("ai_draft_hint");
    var self = this;
    var api = {
      el: el,
      onChange: null,
      text: function () { return area.value; },
      // sent or not, the text stays as it was left
      lock: function (sent) {
        var final = area.value.trim();
        var p = document.createElement("p");
        p.className = "snkr-ai-draft-sent";
        p.textContent = final;
        area.parentNode.replaceChild(p, area);
        hint.textContent = sent ? self._t("ai_draft_sent") : "";
        return final;
      },
    };
    var update = function () {
      count.textContent = limit > 0 ? area.value.length + " / " + limit : String(area.value.length);
      count.classList.toggle("is-over", limit > 0 && area.value.length > limit);
      if (api.onChange) api.onChange();
    };
    area.addEventListener("input", update);
    // typing in the draft is not typing a question
    area.addEventListener("keydown", function (e) { e.stopPropagation(); });
    update();
    return api;
  };

  Widget.prototype._ask = function (text) {
    text = String(text || "").trim();
    if (!text || this.streaming) return;
    this._input.value = text;
    this._send();
  };

  Widget.prototype._renderWelcome = function () {
    var a = this._assistant;
    if (!a || !this._aiWelcome) return;
    var self = this;
    var empty = !this._messages.querySelector(".snkr-row") && !this._chatEnded;
    this._aiWelcome.hidden = !empty;
    this._messages.style.display = empty ? "none" : "flex";
    var newBtn = this._shadow.getElementById("snkr-ai-new");
    if (newBtn) newBtn.hidden = empty;

    if (!empty) { this._aiMenuOpen = false; return; }

    var first = String((this._user && this._user.name) || "").trim().split(/\s+/)[0] || "";
    // A greeting with {name} needs a name; without one, the plain greeting is used.
    var greeting = a.greeting && (first || a.greeting.indexOf("{name}") === -1)
      ? a.greeting.split("{name}").join(first)
      : first ? this._t("ai_greeting_named", { name: first }) : this._t("ai_greeting");
    this._aiWelcome.innerHTML =
      '<div class="snkr-ai-hero">' + this._mark() + '</div>' +
      '<h3 class="snkr-ai-greet">' + esc(greeting) + '</h3>' +
      '<p class="snkr-ai-sub">' + esc(a.subtitle || this._t("ai_subtitle")) + '</p>' +
      '<div class="snkr-ai-topics"></div>' +
      '<div class="snkr-ai-starters"></div>';
    this._renderTopics();
    this._renderStarters();
  };

  // The topic in use: the one picked, else the first chip
  Widget.prototype._aiActiveTopic = function () {
    var a = this._assistant;
    var cats = a.categories;
    if (cats.some(function (c) { return c.id === a.active; })) return a.active;
    var first = cats.filter(this._aiPinned.bind(this))[0] || cats[0];
    return first ? first.id : "";
  };

  // A topic is a chip as it comes (a "more" one is not), unless the user switched it
  Widget.prototype._aiPinned = function (c) {
    return !c.more !== (this._assistant.switched.indexOf(c.id) !== -1);
  };

  // The chips (the pinned topics, and the one in use), then the "+" with every topic
  Widget.prototype._renderTopics = function () {
    var a = this._assistant;
    var row = this._aiWelcome && this._aiWelcome.querySelector(".snkr-ai-topics");
    if (!a || !row) return;
    var self = this;
    var cats = a.categories;
    var active = this._aiActiveTopic();
    var pick = function (id) {
      a.active = id;
      self._aiMenuOpen = false;
      self._renderTopics();
      self._renderStarters();
    };
    row.innerHTML = "";
    if (!cats.length) return;
    cats.forEach(function (c) {
      if (!self._aiPinned(c) && c.id !== active) return;
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "snkr-ai-cat" + (c.id === active ? " is-active" : "");
      btn.setAttribute("aria-pressed", c.id === active ? "true" : "false");
      btn.innerHTML = aiIcon(c.icon) + esc(c.label);
      btn.addEventListener("click", function (e) { e.stopPropagation(); pick(c.id); });
      row.appendChild(btn);
    });

    var more = document.createElement("button");
    more.type = "button";
    more.className = "snkr-ai-more";
    more.title = this._aiMenuOpen ? "" : this._t("ai_more_topics");
    more.setAttribute("aria-label", this._t("ai_more_topics"));
    more.setAttribute("aria-haspopup", "true");
    more.setAttribute("aria-expanded", this._aiMenuOpen ? "true" : "false");
    more.innerHTML = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg>';
    more.addEventListener("click", function (e) {
      e.stopPropagation();
      self._aiMenuOpen = !self._aiMenuOpen;
      self._renderTopics();
      if (self._aiMenuOpen) {
        var firstRow = row.querySelector(".snkr-ai-menu-pick");
        if (firstRow) firstRow.focus();
      }
    });
    row.appendChild(more);
    if (!this._aiMenuOpen) return;

    var counts = {};
    (this._cfg.suggestions || []).forEach(function (s) {
      if (s && s.category) counts[s.category] = (counts[s.category] || 0) + 1;
    });
    var menu = document.createElement("div");
    menu.className = "snkr-ai-menu";
    menu.innerHTML = '<div class="snkr-ai-menu-head"><span></span><span></span></div><ul></ul>';
    menu.querySelector(".snkr-ai-menu-head span").textContent = this._t("ai_topics");
    menu.querySelector(".snkr-ai-menu-head span + span").textContent = this._t("ai_show_as_chip");
    var ul = menu.querySelector("ul");
    cats.forEach(function (c) {
      var li = document.createElement("li");
      var n = counts[c.id] || 0;
      var open = document.createElement("button");
      open.type = "button";
      open.className = "snkr-ai-menu-pick" + (c.id === active ? " is-active" : "");
      open.innerHTML = aiIcon(c.icon) + '<span class="snkr-ai-menu-label">' + esc(c.label) + '</span>' +
        '<span class="snkr-ai-menu-count">' + esc(n === 1 ? self._t("ai_guide") : self._t("ai_guides", { n: n })) + '</span>';
      open.addEventListener("click", function (e) { e.stopPropagation(); pick(c.id); });
      var pin = document.createElement("button");
      pin.type = "button";
      pin.className = "snkr-ai-menu-pin";
      var pinned = self._aiPinned(c);
      pin.setAttribute("aria-pressed", pinned ? "true" : "false");
      pin.setAttribute("aria-label", self._t("ai_pin_topic", { label: c.label }));
      pin.innerHTML = '<span>' + (pinned ? CHECK_ICON : "") + '</span>';
      pin.addEventListener("click", function (e) {
        e.stopPropagation();
        var at = a.switched.indexOf(c.id);
        if (at === -1) a.switched.push(c.id); else a.switched.splice(at, 1);
        try { localStorage.setItem("snkr-topics:" + self.widgetId, JSON.stringify(a.switched)); } catch (_) {}
        self._renderTopics();
        var again = row.querySelectorAll(".snkr-ai-menu-pin")[cats.indexOf(c)];
        if (again) again.focus();
      });
      li.appendChild(open);
      li.appendChild(pin);
      ul.appendChild(li);
    });
    menu.addEventListener("keydown", function (e) {
      if (e.key !== "Escape") return;
      e.stopPropagation();
      self._aiMenuOpen = false;
      self._renderTopics();
      var plus = row.querySelector(".snkr-ai-more");
      if (plus) plus.focus();
    });
    row.appendChild(menu);
    // the list opens below the chips: scroll the welcome so all of it shows (layout offsets, so the opening
    // animation's scale does not count)
    var welcome = this._aiWelcome;
    var bottom = row.offsetTop + menu.offsetTop + menu.offsetHeight + 12;
    if (bottom > welcome.scrollTop + welcome.clientHeight) welcome.scrollTop = bottom - welcome.clientHeight;
  };

  // The starter questions of the topic in use
  Widget.prototype._renderStarters = function () {
    var list = this._aiWelcome && this._aiWelcome.querySelector(".snkr-ai-starters");
    if (!list) return;
    var self = this;
    var active = this._aiActiveTopic();
    list.innerHTML = "";
    (this._cfg.suggestions || []).forEach(function (s) {
      if (!s || typeof s !== "object") return;
      if (active && s.category && s.category !== active) return;
      var prompt = s.prompt || s.title;
      if (!prompt) return;
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "snkr-ai-starter";
      btn.innerHTML = aiIcon(s.icon) + '<span class="snkr-ai-starter-label">' + esc(s.title || prompt) + '</span><span class="snkr-ai-chev">' + AI_CHEVRON + '</span>';
      btn.addEventListener("click", function (e) { e.stopPropagation(); self._ask(prompt); });
      list.appendChild(btn);
    });
  };

  // Turn links that stand on a line of their own into buttons below the answer.
  Widget.prototype._decorateAnswer = function (bubble, arriving) {
    var self = this;
    Array.prototype.forEach.call(bubble.querySelectorAll(".snkr-tb-foot[data-rows]"), function (foot) {
      var n = parseInt(foot.getAttribute("data-rows"), 10) || 0;
      foot.textContent = n === 1 ? self._t("ai_row") : self._t("ai_rows", { n: n });
    });
    var actions = [];
    var questions = [];
    // With a page list from the host, an in-app link must be one of its pages; any other is left as text.
    var pages = this._pages;
    var checkPages = pages.length > 0;
    Array.prototype.slice.call(bubble.querySelectorAll("a")).forEach(function (link) {
      var href = link.getAttribute("href") || "";
      if (checkPages && href.charAt(0) === "/" && href.charAt(1) !== "/" && !isKnownPage(pages, href)) {
        var line = link.parentElement;
        if (line && (line.tagName === "P" || line.tagName === "LI") && line.textContent.trim() === link.textContent.trim()) {
          var list = line.parentElement;
          line.parentNode.removeChild(line);
          if (list && (list.tagName === "UL" || list.tagName === "OL") && !list.children.length) list.parentNode.removeChild(list);
        } else {
          link.parentNode.replaceChild(document.createTextNode(link.textContent), link);
        }
      }
    });
    Array.prototype.slice.call(bubble.querySelectorAll("a")).forEach(function (link) {
      var line = link.parentElement;
      if (!line || (line.tagName !== "P" && line.tagName !== "LI")) return;
      if (line.textContent.trim() !== link.textContent.trim()) return;
      var href = link.getAttribute("href") || "";
      if (href === "#ask") questions.push(link.textContent.trim());
      else actions.push(link);
      var list = line.parentElement;
      line.parentNode.removeChild(line);
      if (list && (list.tagName === "UL" || list.tagName === "OL") && !list.children.length) {
        list.parentNode.removeChild(list);
      }
    });
    if (actions.length) {
      var row = document.createElement("div");
      row.className = "snkr-ai-actions";
      actions.forEach(function (link) {
        link.className = "snkr-ai-action";
        link.insertAdjacentHTML("beforeend", AI_CHEVRON);
        row.appendChild(link);
      });
      bubble.appendChild(row);
    }
    if (questions.length) {
      var qs = document.createElement("div");
      qs.className = "snkr-ai-qs";
      questions.forEach(function (q) {
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "snkr-ai-q";
        btn.setAttribute("data-q", q);
        btn.textContent = q;
        qs.appendChild(btn);
      });
      bubble.appendChild(qs);
    }
    bubble.classList.add("snkr-ai-done");
    if (arriving) bubble.classList.add("snkr-ai-arrive");
  };

  // ── Open / Close ──────────────────────────────────────────────────────────────

  // opts.screen === 'chat' lets a host-app trigger (e.g. a "Send us a message"
  // button next to a record the visitor is looking at) open straight into the
  // conversation view instead of the home tab — typically paired with
  // setContext() so the agent already knows what the visitor means by "this".
  Widget.prototype.open = function (opts) {
    var forceChat = !!(opts && opts.screen === "chat");
    this._isOpen = true;
    // Feature 5: clear notification badge
    this._badge.classList.remove("show");
    this._backgrounded = false;
    // Feature 4: hide ambient probe
    if (this._probe) this._probe.classList.remove("show");
    this._toggle.innerHTML = I.x;
    // Re-append badge (innerHTML replaced above)
    this._toggle.appendChild(this._badge);
    this._toggle.setAttribute("aria-label", this._t("close_chat"));
    this._panel.classList.add("open");
    if (this._container && !this._onOpenChange) this._host.style.display = "block";
    if (this._onOpenChange) { try { this._onOpenChange(true); } catch (err) { console.error("[SynkoraWidget] onOpenChange", err); } }

    // For identified users: load server history on first open.
    // This restores conversations across devices/browsers automatically.
    if (this._user && this._user.id && !this._serverHistoryLoaded && this._messages.children.length === 0) {
      this._serverHistoryLoaded = true; // set now to prevent double-fetch
      this._loadServerHistory(forceChat);
      return; // _loadServerHistory decides what screen to show after fetch
    }

    if (forceChat) {
      this._showChat();
      return;
    }

    // Always show home screen when opening (unless chat already has messages)
    if (this._messages.children.length === 0) {
      this._showHome();
      // Feature 3: check for pioneer notification
      this._checkPioneer();
    } else {
      this._showChat();
    }
  };

  Widget.prototype.close = function () {
    this._saveToHistory();
    this._isOpen = false;
    this._toggle.innerHTML = I.chat;
    // Re-append badge after innerHTML replacement
    this._toggle.appendChild(this._badge);
    this._toggle.setAttribute("aria-label", this._t("open_chat"));
    this._panel.classList.remove("open");
    // Close dropdown if open
    var dd = this._shadow.getElementById("snkr-menu-dropdown");
    if (dd) dd.classList.remove("open");
    if (this._container && !this._onOpenChange) this._host.style.display = "none";
    if (this._onOpenChange) { try { this._onOpenChange(false); } catch (err) { console.error("[SynkoraWidget] onOpenChange", err); } }
  };

  // Show or hide the floating chat button (and its hint bubble).
  Widget.prototype._applyLauncher = function () {
    var hidden = !!this._container || this._launcher === "none";
    this._toggle.style.display = hidden ? "none" : "";
    if (this._probe) this._probe.style.display = hidden ? "none" : "";
  };

  // ── Messages ──────────────────────────────────────────────────────────────────

  Widget.prototype._hideEmpty = function () {
    this._messages.style.display = "flex";
  };

  Widget.prototype._row = function (type) {
    this._hideEmpty();
    // Switch to chat screen on first message
    if (!this._chat.classList.contains("active")) {
      this._showChat();
    }
    var row = document.createElement("div");
    row.className = "snkr-row " + type;

    var inner = document.createElement("div");
    inner.className = "snkr-row-inner";

    var bubble = document.createElement("div");
    bubble.className = "snkr-bubble";

    if (type === "agent") {
      var agentAv = document.createElement("div");
      agentAv.className = "snkr-msg-avatar snkr-agent-avatar";
      agentAv.innerHTML = this._assistant ? this._mark() : I.sparkle;
      inner.appendChild(agentAv);
      inner.appendChild(bubble);
    } else if (type === "user") {
      inner.appendChild(bubble);
      var userAv = document.createElement("div");
      userAv.className = "snkr-msg-avatar snkr-user-avatar";
      userAv.innerHTML = I.person;
      inner.appendChild(userAv);
    } else {
      inner.appendChild(bubble);
    }
    row.appendChild(inner);

    // Show "AgentName · time" below agent bubbles, just timestamp below user
    if (type !== "error") {
      var ts = document.createElement("div");
      ts.className = "snkr-ts";
      if (type === "agent") {
        ts.textContent = this._cfg.agentName + " · " + timeNow(this._localeTag);
      } else {
        ts.textContent = timeNow(this._localeTag);
      }
      row.appendChild(ts);
    }

    this._messages.appendChild(row);
    if (this._assistant) this._renderWelcome();
    this._scroll();
    return bubble;
  };

  // The stored anonymous session was refused: forget it and the conversation it belonged to.
  // Only for anonymous visitors, once per message; true when there was one to drop.
  Widget.prototype._dropStaleSession = function () {
    if (!this._sessionToken || this._user || this._identityToken) return false;
    this._sessionToken = null;
    this.conversationId = null;
    try { localStorage.removeItem(this._sessionTokenKey); } catch (_) {}
    return true;
  };

  // ── Charts ───────────────────────────────────────────────────────────────────
  // What a chart event, a saved conversation or this browser's own history says about a chart,
  // as { title, type, labelTitle, labels, series, prefix, suffix, view, summary }; null unless it
  // is labels with numeric series. Everything drawn passes through here and is set as text.
  var CHART_MAX_POINTS = 366, CHART_MAX_SERIES = 4, CHART_ROWS = 8, CHART_X_LABELS = 6;

  function chartText(value, limit) {
    return typeof value === "string" || typeof value === "number" ? String(value).slice(0, limit) : "";
  }

  function normChart(raw) {
    if (!raw || typeof raw !== "object") return null;
    var c = raw.chart && typeof raw.chart === "object" ? raw.chart : raw;
    var data = c.data || c.chart_data;
    if (!data || !Array.isArray(data.labels) || !Array.isArray(data.datasets)) return null;
    var labels = data.labels.slice(0, CHART_MAX_POINTS).map(function (label) { return chartText(label, 60); });
    var series = [];
    data.datasets.slice(0, CHART_MAX_SERIES).forEach(function (set, index) {
      if (!set || !Array.isArray(set.data)) return;
      var values = labels.map(function (_, at) {
        var value = set.data[at];
        return typeof value === "number" && isFinite(value) ? value : null;
      });
      if (values.some(function (value) { return value !== null; })) {
        series.push({ name: chartText(set.label, 60) || "Series " + (index + 1), values: values });
      }
    });
    if (!labels.length || !series.length) return null;
    var kind = String(c.chart_type || c.type || "");
    var stat = c.summary && typeof c.summary === "object" ? c.summary : null;
    // a number is shown in the reader's number format, text as it is
    var figure = stat && typeof stat.value === "number" && isFinite(stat.value) ? stat.value : stat ? chartText(stat.value, 40) : "";
    var summary = figure !== "" && chartText(stat.label, 120)
      ? { value: figure, label: chartText(stat.label, 120),
          detail: chartText(stat.detail, 160), period: chartText(stat.period, 160) }
      : null;
    var dates = c.label_format === "day" || c.label_format === "month" ? c.label_format : "";
    if (dates && !labels.every(function (label) { return chartDate(label, dates); })) dates = "";
    return {
      title: chartText(c.title, 120),
      type: kind === "line" || kind === "area" ? "line" : "bar",
      labelTitle: chartText(c.label_title, 60),
      labels: labels,
      labelFormat: dates,
      series: series,
      prefix: typeof c.prefix === "string" ? c.prefix.slice(0, 12) : "",
      suffix: typeof c.suffix === "string" ? c.suffix.slice(0, 12) : "",
      view: c.view === "table" ? "table" : "chart",
      summary: summary,
    };
  }

  // The day ("2026-11-03") or month ("2026-11") a label names, or null
  function chartDate(label, format) {
    var parts = (format === "month" ? /^(\d{4})-(\d{2})$/ : /^(\d{4})-(\d{2})-(\d{2})$/).exec(label);
    if (!parts) return null;
    var date = new Date(Date.UTC(+parts[1], +parts[2] - 1, parts[3] ? +parts[3] : 1));
    return date.getUTCMonth() === +parts[2] - 1 ? date : null;
  }

  // normChart's own output in the shape normChart reads, for this browser's history
  function chartForHistory(chart) {
    return {
      title: chart.title, chart_type: chart.type, label_title: chart.labelTitle, label_format: chart.labelFormat,
      data: { labels: chart.labels, datasets: chart.series.map(function (s) { return { label: s.name, data: s.values }; }) },
      prefix: chart.prefix, suffix: chart.suffix, view: chart.view, summary: chart.summary,
    };
  }

  // The top of the value axis and its step: 1, 2, 2.5 or 5 times a power of ten, four steps or fewer
  function chartScale(max) {
    if (!(max > 0)) return { top: 1, step: 1 };
    var rough = max / 4;
    var power = Math.pow(10, Math.floor(Math.log(rough) / Math.LN10));
    var step = [1, 2, 2.5, 5, 10].map(function (m) { return m * power; })
      .filter(function (s) { return s >= rough; })[0] || 10 * power;
    return { top: step * Math.ceil(max / step), step: step };
  }

  function chartEl(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  Widget.prototype._chartNumber = function (value, chart, compact) {
    if (value === null) return "–";
    var text;
    try {
      text = new Intl.NumberFormat(this._localeTag || undefined, compact
        ? { notation: "compact", maximumFractionDigits: 1 }
        : { maximumFractionDigits: 2 }).format(value);
    } catch (_) { text = String(Math.round(value * 100) / 100); }
    return chart.prefix + text + chart.suffix;
  };

  Widget.prototype._chartDates = function (dates, options) {
    options.timeZone = "UTC";
    var formatter = new Intl.DateTimeFormat(this._localeTag || undefined, options);
    return dates.map(function (date) { return formatter.format(date); });
  };

  // Labels that are days or months, in the reader's date format: short under the chart, in full elsewhere
  Widget.prototype._chartLabels = function (chart) {
    var plain = { axis: chart.labels, full: chart.labels };
    if (!chart.labelFormat) return plain;
    var dates = chart.labels.map(function (label) { return chartDate(label, chart.labelFormat); });
    var years = dates[0].getUTCFullYear() !== dates[dates.length - 1].getUTCFullYear();
    try {
      if (chart.labelFormat === "month") {
        return { axis: this._chartDates(dates, { month: "short", year: "2-digit" }),
                 full: this._chartDates(dates, { month: "long", year: "numeric" }) };
      }
      return { axis: this._chartDates(dates, years ? { day: "numeric", month: "short", year: "2-digit" } : { day: "numeric", month: "short" }),
               full: this._chartDates(dates, { day: "numeric", month: "short", year: "numeric" }) };
    } catch (_) { return plain; }
  };

  // A period written as "2026-11-01/2026-11-30" is shown in the reader's date format
  Widget.prototype._chartPeriod = function (text) {
    var parts = /^(\d{4}-\d{2}-\d{2})\/(\d{4}-\d{2}-\d{2})$/.exec(text);
    var from = parts && chartDate(parts[1], "day"), to = parts && chartDate(parts[2], "day");
    if (!from || !to) return text;
    try {
      var formatter = new Intl.DateTimeFormat(this._localeTag || undefined, { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });
      return formatter.formatRange ? formatter.formatRange(from, to) : formatter.format(from) + " – " + formatter.format(to);
    } catch (_) { return text; }
  };

  // The headline figure, the chart or table, and the switch between the two
  Widget.prototype._chartBlock = function (chart) {
    var self = this;
    var block = chartEl("div", "snkr-chart");
    chart.shown = this._chartLabels(chart);
    if (chart.summary) {
      var stat = chartEl("div", "snkr-chart-stat");
      var figure = chart.summary.value;
      stat.appendChild(chartEl("div", "snkr-chart-stat-value", typeof figure === "number" ? this._chartNumber(figure, chart) : figure));
      stat.appendChild(chartEl("div", "snkr-chart-stat-label", chart.summary.label));
      if (chart.summary.detail) stat.appendChild(chartEl("div", "snkr-chart-stat-note", chart.summary.detail));
      if (chart.summary.period) stat.appendChild(chartEl("div", "snkr-chart-stat-note", this._chartPeriod(chart.summary.period)));
      block.appendChild(stat);
    }
    var card = chartEl("div", "snkr-chart-card");
    if (chart.title) card.appendChild(chartEl("div", "snkr-chart-title", chart.title));
    block.appendChild(card);

    // Bars and lines start at zero, so a negative figure is shown in the table only
    var drawable = chart.series.every(function (s) { return s.values.every(function (v) { return v === null || v >= 0; }); });
    var plot = drawable ? this._chartPlot(chart) : null;
    var table = this._chartTable(chart);
    card.appendChild(table);
    if (!plot) return block;
    card.insertBefore(plot, table);

    var toggle = chartEl("button", "snkr-chart-toggle");
    toggle.type = "button";
    var show = function (view) {
      plot.hidden = view !== "chart";
      table.hidden = view === "chart";
      toggle.textContent = self._t(view === "chart" ? "chart_show_table" : "chart_show_chart");
      toggle._view = view;
    };
    toggle.addEventListener("click", function () {
      show(toggle._view === "chart" ? "table" : "chart");
      self._scroll();
    });
    show(chart.view);
    block.appendChild(toggle);
    return block;
  };

  Widget.prototype._chartPlot = function (chart) {
    var self = this;
    var count = chart.labels.length;
    var max = 0;
    chart.series.forEach(function (s) { s.values.forEach(function (v) { if (v > max) max = v; }); });
    var scale = chartScale(max);
    var height = function (value) { return (value === null ? 0 : value / scale.top * 100); };

    var plot = chartEl("div", "snkr-chart-plot");
    plot.setAttribute("role", "img");
    plot.setAttribute("aria-label", chart.title || chart.series[0].name);

    if (chart.series.length > 1) {
      var legend = chartEl("div", "snkr-chart-legend");
      chart.series.forEach(function (s, index) {
        var item = chartEl("span", "snkr-chart-key");
        item.appendChild(chartEl("i", "snkr-chart-dot s" + index));
        item.appendChild(chartEl("span", "", s.name));
        legend.appendChild(item);
      });
      plot.appendChild(legend);
    }

    var body = chartEl("div", "snkr-chart-body");
    var axis = chartEl("div", "snkr-chart-y");
    var area = chartEl("div", "snkr-chart-area");
    for (var tick = scale.top; tick >= -scale.step / 2; tick -= scale.step) {
      var at = Math.max(tick, 0);
      var mark = chartEl("span", "", this._chartNumber(at, chart, true));
      mark.style.bottom = height(at) + "%";
      axis.appendChild(mark);
      var line = chartEl("div", "snkr-chart-line");
      line.style.bottom = height(at) + "%";
      area.appendChild(line);
    }

    if (chart.type === "line") {
      var NS = "http://www.w3.org/2000/svg";
      var svg = document.createElementNS(NS, "svg");
      svg.setAttribute("viewBox", "0 0 100 100");
      svg.setAttribute("preserveAspectRatio", "none");
      svg.setAttribute("class", "snkr-chart-svg");
      chart.series.forEach(function (s, index) {
        var path = "", fill = "", open = false, startX = 0, lastX = 0;
        s.values.forEach(function (value, i) {
          var x = (i + 0.5) / count * 100;
          if (value === null) {
            if (open) fill += "L" + lastX + " 100 L" + startX + " 100 Z ";
            open = false;
            return;
          }
          var point = x + " " + (100 - height(value));
          path += (open ? "L" : "M") + point + " ";
          fill += (open ? "L" : "M") + point + " ";
          if (!open) startX = x;
          open = true;
          lastX = x;
        });
        if (open) fill += "L" + lastX + " 100 L" + startX + " 100 Z";
        if (chart.series.length === 1) {
          var under = document.createElementNS(NS, "path");
          under.setAttribute("d", fill);
          under.setAttribute("class", "snkr-chart-fill s" + index);
          svg.appendChild(under);
        }
        var stroke = document.createElementNS(NS, "path");
        stroke.setAttribute("d", path);
        stroke.setAttribute("class", "snkr-chart-stroke s" + index);
        stroke.setAttribute("vector-effect", "non-scaling-stroke");
        svg.appendChild(stroke);
      });
      area.appendChild(svg);
    }

    var cols = chartEl("div", "snkr-chart-cols" + (count > 40 ? " dense" : ""));
    cols.style.setProperty("--snkr-chart-n", String(chart.series.length));
    var tip = chartEl("div", "snkr-chart-tip");
    tip.hidden = true;
    var point = function (index) {
      while (tip.firstChild) tip.removeChild(tip.firstChild);
      tip.appendChild(chartEl("div", "snkr-chart-tip-label", chart.shown.full[index]));
      chart.series.forEach(function (s, order) {
        var row = chartEl("div", "snkr-chart-tip-row");
        row.appendChild(chartEl("i", "snkr-chart-dot s" + order));
        row.appendChild(chartEl("span", "", s.name + ": "));
        row.appendChild(chartEl("b", "", self._chartNumber(s.values[index], chart)));
        tip.appendChild(row);
      });
      // keep the note inside the plot at either end
      var middle = (index + 0.5) / count * 100;
      tip.style.left = Math.min(Math.max(middle, 22), 78) + "%";
      tip.hidden = false;
    };
    chart.labels.forEach(function (_, index) {
      var col = chartEl("div", "snkr-chart-col");
      if (chart.type === "bar") {
        chart.series.forEach(function (s, order) {
          var bar = chartEl("div", "snkr-chart-bar s" + order);
          bar.style.height = height(s.values[index]) + "%";
          col.appendChild(bar);
        });
      }
      col.addEventListener("mouseenter", function () { point(index); });
      col.addEventListener("click", function () { point(index); });
      cols.appendChild(col);
    });
    cols.addEventListener("mouseleave", function () { tip.hidden = true; });
    area.appendChild(cols);
    area.appendChild(tip);
    body.appendChild(axis);
    body.appendChild(area);
    plot.appendChild(body);

    // a few evenly spaced labels, so they stay readable however many points there are
    var names = chartEl("div", "snkr-chart-x");
    // as many as fit side by side in a narrow panel, going by the longest of them
    var longest = chart.shown.axis.reduce(function (most, label) { return Math.max(most, label.length); }, 1);
    var fit = Math.max(2, Math.min(CHART_X_LABELS, Math.floor(220 / (longest * 5.5 + 10))));
    var every = Math.ceil(count / fit);
    chart.shown.axis.forEach(function (label, index) {
      var cell = chartEl("div", "snkr-chart-xl");
      if (index % every === 0) cell.appendChild(chartEl("span", "", label));
      names.appendChild(cell);
    });
    plot.appendChild(names);
    return plot;
  };

  Widget.prototype._chartTable = function (chart) {
    var self = this;
    var wrap = chartEl("div", "snkr-table-wrap snkr-chart-table");
    var table = chartEl("table");
    var head = chartEl("tr");
    head.appendChild(chartEl("th", "", chart.labelTitle));
    chart.series.forEach(function (s) { head.appendChild(chartEl("th", "snkr-tb-right", s.name)); });
    var thead = chartEl("thead");
    thead.appendChild(head);
    table.appendChild(thead);
    var tbody = chartEl("tbody");
    chart.shown.full.forEach(function (label, index) {
      var row = chartEl("tr");
      if (index >= CHART_ROWS) row.className = "snkr-chart-more";
      row.appendChild(chartEl("td", "snkr-tb-first", label));
      chart.series.forEach(function (s) {
        row.appendChild(chartEl("td", "snkr-tb-right", self._chartNumber(s.values[index], chart)));
      });
      tbody.appendChild(row);
    });
    table.appendChild(tbody);
    wrap.appendChild(table);
    if (chart.labels.length > CHART_ROWS) {
      var more = chartEl("button", "snkr-chart-rows");
      more.type = "button";
      var all = false;
      var label = function () {
        more.textContent = all ? self._t("chart_show_fewer") : self._t("chart_show_all", { n: chart.labels.length });
        wrap.classList.toggle("all", all);
      };
      more.addEventListener("click", function () { all = !all; label(); });
      label();
      wrap.appendChild(more);
    }
    return wrap;
  };

  // Charts under an answer; they are kept on the bubble so this browser's history has them too
  Widget.prototype._addCharts = function (bubble, charts) {
    var self = this;
    var shown = (charts || []).map(normChart).filter(Boolean).slice(0, 4);
    if (!shown.length) return;
    shown.forEach(function (chart) { bubble.appendChild(self._chartBlock(chart)); });
    bubble.classList.add("snkr-has-chart");
    bubble._snkrCharts = shown.map(chartForHistory);
  };

  Widget.prototype._addAgent = function () {
    return this._row("agent");
  };

  Widget.prototype._addUser = function (text, context) {
    var b = this._row("user");
    b.textContent = text;
    b._snkrRaw = { text: String(text || ""), fmt: "text" };
    this._userContext(b, context);
  };

  // The page a question was asked about, above it (assistant layout)
  Widget.prototype._userContext = function (bubble, context) {
    if (!this._assistant || !context) return;
    var label = document.createElement("span");
    label.className = "snkr-ai-uctx";
    label.innerHTML = AI_PIN.replace(/width="16" height="16"/, 'width="12" height="12"') + "<span></span>";
    label.querySelector("span").textContent = String(context);
    bubble.insertBefore(label, bubble.firstChild);
  };

  Widget.prototype._addError = function (text) {
    var b = this._row("error");
    b.textContent = text;
  };

  Widget.prototype._typing = function () {
    this._hideEmpty();
    var wrap = document.createElement("div");
    wrap.className = "snkr-row agent";
    var inner = document.createElement("div");
    inner.className = "snkr-row-inner";
    var agentAv = document.createElement("div");
    agentAv.className = "snkr-msg-avatar snkr-agent-avatar";
    agentAv.innerHTML = this._assistant ? this._mark() : I.sparkle;
    inner.appendChild(agentAv);
    var dots = document.createElement("div");
    dots.id = "snkr-typing";
    dots.innerHTML = "<span></span><span></span><span></span>";
    inner.appendChild(dots);
    wrap.appendChild(inner);
    this._messages.appendChild(wrap);
    this._scroll();
    return wrap;
  };

  Widget.prototype._remove = function (el) {
    if (el && el.parentNode) el.parentNode.removeChild(el);
  };

  Widget.prototype._scroll = function () {
    this._messages.scrollTop = this._messages.scrollHeight;
  };

  Widget.prototype._busy = function (on) {
    this.streaming = on;
    this._sendBtn.disabled = on;
    this._input.disabled = on;
  };

  // ── Send & Stream ─────────────────────────────────────────────────────────────

  Widget.prototype._send = function () {
    var text = this._input.value.trim();
    if (!text || this.streaming || this._chatEnded) return;

    // Hide chat chips once user sends first message
    this._chatChips.classList.remove("show");

    // Append attached file reference to message text
    if (this._attachedFile) {
      text = text + "\n\n[Attached: " + this._attachedFile.name + "]";
      this._clearAttachedFile();
    }

    this._input.value = "";
    this._input.style.height = "auto";
    var pageContext = this._contextToSend();
    if (this._quietSend) this._quietSend = false;
    else this._addUser(text, pageContext && pageContext.label);

    var self = this;
    this._typingEl = this._typing();
    this._busy(true);
    this._agentText   = "";
    this._agentBubble = null;
    // Feature 1+3: reset per-turn tool counter
    this._toolsUsed = 0;
    this._sherlockEl = null;
    this._sherlockSteps = {};
    this._aiStepEls = {};
    this._aiStepsEl = null;
    // Feature 5: track if tab goes hidden during streaming
    this._backgrounded = false;
    if (this._visHandler) document.removeEventListener("visibilitychange", this._visHandler);
    this._visHandler = function () {
      if (document.hidden) self._backgrounded = true;
    };
    document.addEventListener("visibilitychange", this._visHandler);
    // Feature 5: request notification permission on first send (non-blocking)
    if (typeof Notification !== "undefined" && Notification.permission === "default") {
      try { Notification.requestPermission(); } catch (_) {}
    }

    // Built per attempt, so a retry after a stale session goes without it
    var post = () =>
      streamFetch(this.apiUrl + "/widgets/chat", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Widget-API-Key": this.apiKey,
        },
        body: JSON.stringify({
          message: text,
          language: this._localeTag,
          session_id: this.sessionId,
          conversation_id: this.conversationId || undefined,
          user: this._user || undefined,
          user_hash: this._userHash || undefined,
          identity_token: this._identityToken || undefined,
          session_token: this._sessionToken || undefined,
          page_context: pageContext,
          pages: this._assistant && this._pages.length ? this._pages : undefined,
        }),
      });
    post()
      .then(function (res) {
        // An expired anonymous session (they last a day) is dropped once and the message sent again, fresh
        return res.status === 403 && self._dropStaleSession() ? post() : res;
      })
      .then(function (res) {
        if (!res.ok) {
          return res.text().then(function (t) { throw new Error(t || "HTTP " + res.status); });
        }
        return res;
      })
      .then(function (res) {
        var reader = res.body.getReader();
        var dec    = new TextDecoder();
        var buf    = "";

        function pump() {
          return reader.read().then(function (r) {
            if (r.done) { self._finish(); return; }
            buf += dec.decode(r.value, { stream: true });
            var parts = buf.split("\n\n");
            buf = parts.pop();
            parts.forEach(function (p) {
              p.split("\n").forEach(function (line) {
                if (line.slice(0, 6) === "data: ") self._evt(line.slice(6));
              });
            });
            return pump();
          });
        }
        return pump();
      })
      .catch(function (err) {
        self._remove(self._typingEl);
        self._typingEl = null;
        self._remove(self._agentBubble);
        self._agentBubble = null;
        self._addError(self._t("error_generic"));
        console.error("[SynkoraWidget]", err.message);
        self._finish();
      });
  };

  Widget.prototype._evt = function (raw) {
    var evt;
    try { evt = JSON.parse(raw); } catch (_) { return; }

    if (evt.type === "chunk" && evt.content) {
      // Remove typing dots on first chunk; the steps so far move above the answer
      var carried = this._assistant && !this._agentBubble ? this._aiStepsEl : null;
      if (this._typingEl) {
        this._remove(this._typingEl);
        this._typingEl = null;
      }
      // Feature 1: collapse Sherlock panel when text starts flowing
      if (this._sherlockEl) {
        this._sherlockEl.style.opacity = "0.5";
        this._sherlockEl.style.transition = "opacity 0.4s";
      }
      this._agentText += evt.content;
      if (!this._agentBubble) {
        this._agentBubble = this._addAgent();
        this._agentBubble.classList.add("streaming");
        if (carried) this._aiStepsAbove(this._agentBubble, carried);
      }
      this._agentBubble._snkrRaw = { text: this._agentText, fmt: "md" };
      if (!this._agentRenderTimer) {
        this._agentRenderTimer = setTimeout(() => {
          this._agentRenderTimer = null;
          if (this._agentBubble) {
            this._agentBubble.innerHTML = mdParse(this._agentText, true, this._t("copy"));
            this._scroll();
          }
        }, 50);
      }

    } else if (evt.type === "tool_status") {
      if (this._assistant) {
        this._aiToolStatus(evt);
      } else {
        // Feature 1: Sherlock mode — live investigation steps
        this._sherlockStep(evt.tool_name || "tool", evt.status, evt.description, evt.duration_ms);
      }
      if (evt.status === "started") { this._toolsUsed++; }

    } else if (evt.type === "status") {
      if (this._assistant && evt.content) this._aiStep(evt.content, null, false);

    } else if ((evt.type === "done" || evt.type === "session")) {
      if (evt.metadata && evt.metadata.session_token) {
        this._sessionToken = evt.metadata.session_token;
        this.sessionId = evt.metadata.session_id;
        try { localStorage.setItem("snkr_anon_" + this.widgetId, this.sessionId); } catch (_) {}
        try { localStorage.setItem(this._sessionTokenKey, this._sessionToken); } catch (_) {}
      }
      if (evt.metadata && evt.metadata.conversation_id) {
        this.conversationId = evt.metadata.conversation_id;
      }

    } else if (evt.type === "error" && evt.error_code === "USAGE_LIMIT_REACHED" && this._seesUsage()) {
      this._outOfCredit();
    } else if (evt.type === "error") {
      var msg = evt.error || evt.content || this._t("error_default");
      if (this._agentBubble) {
        this._agentBubble.closest(".snkr-row").className = "snkr-row error";
        this._agentBubble.textContent = msg;
        this._agentBubble._snkrRaw = null;
        this._agentBubble.classList.remove("streaming");
      } else {
        this._addError(msg);
      }
    } else if (evt.type === "chart") {
      // drawn under the answer once it is complete (see _finish)
      (this._pendingCharts = this._pendingCharts || []).push(evt);
    } else if (evt.type === "confirmation_required") {
      // shown under the answer once it is complete (see _finish)
      this._pendingConfirmation = evt;
    } else if (evt.type === "approval_required") {
      this._showApprovalCard(evt);
    } else if (evt.type === "handoff_initiated") {
      this._showHandoffBanner(evt);
    } else if (evt.type === "handoff_resolved") {
      this._hideHandoffBanner();
    }
  };

  Widget.prototype._finish = function () {
    // Remove typing dots if stream ended before any chunk (error case)
    if (this._typingEl) {
      this._remove(this._typingEl);
      this._typingEl = null;
    }
    // Final clean render without streaming flag, remove cursor
    if (this._agentRenderTimer) {
      clearTimeout(this._agentRenderTimer);
      this._agentRenderTimer = null;
    }
    if (this._agentBubble) {
      this._agentBubble.innerHTML = mdParse(this._agentText, false, this._t("copy"));
      this._agentBubble.classList.remove("streaming");
      if (this._assistant) this._decorateAnswer(this._agentBubble, true);
    }
    var answerBubble = this._agentBubble;
    if (this._pendingCharts) {
      // an answer that is charts only still gets its own bubble
      if (!answerBubble && this._pendingCharts.some(normChart)) {
        answerBubble = this._agentBubble = this._addAgent();
        answerBubble.classList.add("snkr-ai-done", "snkr-ai-arrive");
      }
      if (answerBubble) this._addCharts(answerBubble, this._pendingCharts);
      this._pendingCharts = null;
    }
    if (this._pendingConfirmation) {
      var cardBubble = this._agentBubble;
      if (!cardBubble) {
        cardBubble = this._addAgent();
        cardBubble.classList.add("snkr-ai-done", "snkr-ai-arrive");
      }
      cardBubble.appendChild(this._planCard(this._pendingConfirmation));
      this._pendingConfirmation = null;
      answerBubble = cardBubble;
    }
    // A confirmed plan only follows the run that carries it out
    if (this._plan && this._plan.end) this._plan.end();
    this._plan = null;
    // What the agent did stays above its answer
    this._aiStepsFinish(answerBubble);
    // Save text before nulling (needed for Feature 5 notification body)
    var _lastAgentText = this._agentText;
    this._busy(false);
    this._agentBubble = null;
    this._agentText   = "";

    // Feature 1: fade out sherlock panel after 2s
    if (this._sherlockEl) {
      var sEl = this._sherlockEl;
      this._sherlockEl = null;
      this._sherlockSteps = {};
      setTimeout(function () {
        sEl.style.opacity = "0";
        sEl.style.transition = "opacity 0.4s";
        setTimeout(function () { if (sEl.parentNode) sEl.parentNode.removeChild(sEl); }, 450);
      }, 2000);
    }

    // Feature 3: store pioneer session if tools were used
    if (this._toolsUsed > 0 && this.conversationId) {
      try {
        var pioneer = { convId: this.conversationId, toolsUsed: this._toolsUsed, ts: Date.now() };
        localStorage.setItem(this._pioneerKey, JSON.stringify(pioneer));
      } catch (_) {}
    }
    this._toolsUsed = 0;

    // Feature 5: show notification badge if tab was hidden
    if (this._visHandler) {
      document.removeEventListener("visibilitychange", this._visHandler);
      this._visHandler = null;
    }
    if (this._backgrounded && !this._isOpen) {
      this._badge.classList.add("show");
      // Also try browser Notification if permission granted
      if (typeof Notification !== "undefined" && Notification.permission === "granted") {
        try {
          new Notification(this._t("notification_replied", { agent: this._cfg.agentName }), {
            body: (_lastAgentText || this._t("answer_ready")).replace(/<[^>]+>/g, "").slice(0, 100),
            icon: this._cfg.agentAvatar || undefined,
          });
        } catch (_) {}
      }
    }
    this._backgrounded = false;
    this._input.focus();
    // Persist the completed turn (user + agent) to localStorage so history
    // is always up-to-date, even if the user never closes the widget.
    this._saveToHistory();
    // the answer used some of the plan
    this._loadUsage();
  };

  // ─── HITL: Approval + Handoff ─────────────────────────────────────────────────

  Widget.prototype._showApprovalCard = function (evt) {
    var self = this;
    var approvalId = evt.approval_id;
    var toolName = evt.tool_name || "action";
    var toolArgs = evt.tool_args || {};

    // Build card HTML
    var argsText = JSON.stringify(toolArgs, null, 2);
    var card = document.createElement("div");
    card.className = "snkr-approval-card";
    card.setAttribute("data-approval-id", approvalId);
    card.innerHTML =
      '<div class="snkr-approval-header">' + esc(this._t("approval_required")) + '<code>' + esc(toolName) + '</code></div>' +
      '<pre class="snkr-approval-args">' + esc(argsText) + '</pre>' +
      '<div class="snkr-approval-actions">' +
      '<button class="snkr-approval-btn snkr-approve">' + esc(this._t("approve")) + '</button>' +
      '<button class="snkr-approval-btn snkr-reject">' + esc(this._t("reject")) + '</button>' +
      '</div>';

    this._messages.appendChild(card);
    this._scroll();

    // Wire buttons
    card.querySelector(".snkr-approve").addEventListener("click", function () {
      self._respondApproval(approvalId, "approved", card);
    });
    card.querySelector(".snkr-reject").addEventListener("click", function () {
      self._respondApproval(approvalId, "rejected", card);
    });
  };

  Widget.prototype._respondApproval = function (approvalId, decision, card) {
    var self = this;
    // Disable buttons immediately to prevent double-clicks
    var btns = card.querySelectorAll(".snkr-approval-btn");
    btns.forEach(function (b) { b.disabled = true; });

    fetch(this.apiUrl + "/widgets/chat/approvals/" + encodeURIComponent(approvalId) + "/respond", {
      method: "POST",
      headers: Object.assign({"Content-Type": "application/json"}, self._authHeaders()),
      body: JSON.stringify({ decision: decision }),
    }).then(function () {
      card.innerHTML = '<div class="snkr-approval-done">' +
        esc(self._t(decision === "approved" ? "approved" : "rejected")) +
        "</div>";
    }).catch(function () {
      card.innerHTML = '<div class="snkr-approval-done">' + esc(self._t("request_failed")) + '</div>';
    });
  };

  Widget.prototype._showHandoffBanner = function (evt) {
    if (this._handoffBanner) return; // already shown
    var self = this;
    var banner = document.createElement("div");
    banner.className = "snkr-handoff-banner";
    banner.innerHTML =
      '<span class="snkr-handoff-icon">\uD83D\uDC64</span> ' +
      '<span>' + esc(this._t("handoff_connected")) + '</span>';
    this._messages.appendChild(banner);
    this._handoffBanner = banner;
    this._scroll();
    // Disable input while in handoff
    if (this._input) this._input.disabled = true;
    if (this._sendBtn) this._sendBtn.disabled = true;
    // Poll for operator replies every 4 seconds
    this._startHandoffPolling();
  };

  Widget.prototype._hideHandoffBanner = function () {
    this._stopHandoffPolling();
    if (this._handoffBanner) {
      var el = this._handoffBanner;
      el.style.opacity = "0";
      el.style.transition = "opacity 0.4s";
      setTimeout(function () { if (el.parentNode) el.parentNode.removeChild(el); }, 400);
      this._handoffBanner = null;
    }
    // Re-enable input
    if (this._input) this._input.disabled = false;
    if (this._sendBtn) this._sendBtn.disabled = false;
    // Show "Support session ended" message
    var note = document.createElement("div");
    note.className = "snkr-system-note";
    note.textContent = this._t("handoff_ended");
    if (this._messages) { this._messages.appendChild(note); this._scroll(); }
  };

  // Track the last-seen message ID to avoid re-rendering existing messages
  Widget.prototype._startHandoffPolling = function () {
    var self = this;
    if (this._handoffPollInterval) return;
    this._handoffPollInterval = setInterval(function () {
      var convId = self.conversationId;
      if (!convId) return;
      fetch(self.apiUrl + "/widgets/chat/history?conversation_id=" + encodeURIComponent(convId), {
        headers: self._authHeaders(),
      })
        .then(function (res) { return res.ok ? res.json() : null; })
        .then(function (data) {
          // WidgetResponse wraps payload in .data; fall back to top-level .messages
          var msgs = (data && data.data && Array.isArray(data.data.messages))
            ? data.data.messages
            : (data && Array.isArray(data.messages) ? data.messages : null);
          if (!msgs) return;
          // Find operator messages newer than last known
          msgs.forEach(function (m) {
            var roleRaw = (m.role && m.role.value) ? m.role.value : String(m.role || "");
            if (roleRaw.toUpperCase() !== "OPERATOR") return;
            var msgId = m.id || m.message_id || "";
            if (!msgId || self._seenHandoffMsgIds[msgId]) return;
            self._seenHandoffMsgIds[msgId] = true;
            self._fillBubble(self._row("agent"), m.content, "text", true);
          });
        })
        .catch(function () {});
    }, 4000);
  };

  Widget.prototype._stopHandoffPolling = function () {
    if (this._handoffPollInterval) {
      clearInterval(this._handoffPollInterval);
      this._handoffPollInterval = null;
    }
    this._seenHandoffMsgIds = {};
  };

  // ─── Public API ────────────────────────────────────────────────────────────────
  //
  // SynkoraWidget.init(cfg)
  //
  // Required options:
  //   widgetId  {string}  — Widget UUID from the Synkora dashboard
  //   apiKey    {string}  — Widget API key from the Synkora dashboard
  //
  // Optional options:
  //   apiUrl    {string}  — Override the Synkora API base URL (default: auto-detected)
  //
  // ── Identity Verification (recommended for authenticated SaaS apps) ──────────
  //
  //   user      {object}  — Logged-in user context. When provided, conversations are
  //                         scoped to this user so history persists across sessions.
  //     user.id       {string}  REQUIRED — Your platform's unique user ID
  //     user.name     {string}  Optional display name shown in Synkora dashboard
  //     user.email    {string}  Optional user email
  //     user.orgId    {string}  Optional org/workspace ID — used for agent routing
  //     user.orgName  {string}  Optional org display name
  //
  //   userHash  {string}  — HMAC-SHA256 signature of the user's ID, computed on your
  //                         server using the widget's identity secret.
  //                         REQUIRED any time `user` is passed — the server rejects an
  //                         identified request with no proof regardless of the widget's
  //                         identity_verification_required setting (that flag only controls
  //                         whether anonymous, no-user sessions are allowed at all).
  //
  //   HOW TO GENERATE userHash (server-side only — never in the browser):
  //
  //     Node.js:
  //       const crypto = require("crypto");
  //       const hash = crypto
  //         .createHmac("sha256", WIDGET_IDENTITY_SECRET)
  //         .update(user.id)
  //         .digest("hex");
  //
  //     Python:
  //       import hmac, hashlib
  //       hash = hmac.new(
  //           WIDGET_IDENTITY_SECRET.encode(),
  //           user_id.encode(),
  //           hashlib.sha256
  //       ).hexdigest()
  //
  //     Ruby:
  //       require "openssl"
  //       hash = OpenSSL::HMAC.hexdigest("SHA256", WIDGET_IDENTITY_SECRET, user_id)
  //
  //     PHP:
  //       $hash = hash_hmac("sha256", $userId, $widgetIdentitySecret);
  //
  //   ⚠  The WIDGET_IDENTITY_SECRET is shown once when you create the widget (or after
  //      regenerating it via POST /api/v1/widgets/{id}/regenerate-identity-secret).
  //      Store it as a server-side environment variable — never expose it to the browser.
  //
  // ── Agent Routing ────────────────────────────────────────────────────────────
  //
  //   When enable_agent_routing=true is set on the widget and user.orgId is provided,
  //   Synkora looks up a pre-configured route table (managed via the widget routes API)
  //   to pick the agent for that org. This lets different customer orgs get different
  //   agents (different knowledge bases, system prompts, tools) from a single widget.
  //   Orgs without a route fall back to the widget's default agent.
  //
  // ── Plan usage (assistant layout) ────────────────────────────────────────────
  //
  //   A widget's users are told nothing about your workspace's plan. To let some of them (an
  //   account owner, say) see how much of it is used, your server adds the claim
  //   "view_usage": true to that user's signed identityToken. They then get a ring under the
  //   composer with the share used, its details on a press, and a message in the conversation
  //   when the plan is used up. Everyone else sees none of it.
  //
  //   onUpgrade {function} — called when such a user presses "Upgrade", for your page to open
  //                          its own plans screen. Without it there is no Upgrade button.
  //
  // ── Examples ─────────────────────────────────────────────────────────────────
  //
  //   Basic (anonymous, no identity verification):
  //     SynkoraWidget.init({
  //       widgetId: "your-widget-id",
  //       apiKey:   "swk_...",
  //     });
  //
  //   With an identified user — userHash is ALWAYS required the moment you pass `user`,
  //   regardless of the widget's identity_verification_required setting. There is no
  //   "identified but unverified" mode: the server rejects any user.id it cannot prove
  //   belongs to the caller, since that ID is used to scope conversation history access.
  //     // 1. Your server computes: hash = HMAC-SHA256(WIDGET_IDENTITY_SECRET, user.id)
  //     // 2. Your server passes the hash to the page (e.g. in a <script> or API response)
  //     SynkoraWidget.init({
  //       widgetId:  "your-widget-id",
  //       apiKey:    "swk_...",
  //       user:      { id: "usr_123", name: "Alice", orgId: "acme" },
  //       userHash:  "{{ server_computed_hash }}",
  //     });
  //
  // ─────────────────────────────────────────────────────────────────────────────

  global.SynkoraWidget = {
    _i: {},
    init: function (cfg) {
      if (!cfg || !cfg.widgetId || !cfg.apiKey) {
        console.error("[SynkoraWidget] widgetId and apiKey are required.");
        return;
      }
      if (this._i[cfg.widgetId]) return;
      var w = new Widget(cfg);
      this._i[cfg.widgetId] = w;
      return w;
    },
    // Pass { screen: "chat" } to open straight into the conversation view
    // instead of the home tab — e.g. from a "Send us a message" button next
    // to a record on your own page, typically paired with setContext():
    //
    //   SynkoraWidget.setContext("widget_123", { type: "rider", summary: "..." });
    //   SynkoraWidget.open("widget_123", { screen: "chat" });
    open:  function (id, opts) { var w = this._i[id]; if (w) w.open(opts); },
    close: function (id) { var w = this._i[id]; if (w) w.close(); },
    // Open or close it, e.g. from your own "Ask AI" button when the bubble is off.
    toggle: function (id, opts) { var w = this._i[id]; if (w) { w._isOpen ? w.close() : w.open(opts); } },
    isOpen: function (id) { var w = this._i[id]; return !!(w && w._isOpen); },
    // Page-context-awareness: push arbitrary, schema-less context describing what the
    // end user is currently looking at, so the agent understands what they mean by
    // "this" / "that" without the user having to spell it out.
    //
    //   SynkoraWidget.setContext("widget_123", {
    //     type: "user_detail",
    //     entity_id: "usr_456",
    //     summary: "Viewing user Jane Doe's profile (Pro plan, joined 2024-01-15)"
    //   });
    //
    // Context persists across messages until replaced or cleared, and is automatically
    // reset to a baseline (current URL/title) on same-page SPA navigation.
    setIdentityToken: function (id, token) {
      var w = this._i[id];
      if (w) { w._identityToken = token; w._loadUsage(); }
    },
    // Replace the list of pages the assistant may link to, e.g. after the user's permissions change.
    setPages: function (id, pages) {
      var w = this._i[id];
      if (w) { w._pages = normalizePages(pages); w._syncContextBar(); }
    },
    setContext: function (id, context) {
      var w = this._i[id];
      if (w) w._setPageContext(context);
    },
    // Reset page context back to the baseline derived from the current URL/title.
    //   SynkoraWidget.clearContext("widget_123");
    clearContext: function (id) {
      var w = this._i[id];
      if (w) w._clearPageContext();
    },
  };

})(window);
