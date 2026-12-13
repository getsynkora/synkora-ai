import 'dart:async';

import 'package:drift/native.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synkora_chat/src/cache/cache_database.dart';
import 'package:synkora_chat/synkora_chat.dart';

/// A client whose replies are scripted, for the assistant layout with
/// "Show each step" and "Ask before making changes" on.
class _ScriptedClient extends SynkoraClient {
  _ScriptedClient(this.replies)
      : super(widgetKey: 'wk_test', baseUrl: 'https://example.test');

  final List<List<SseEvent>> replies;
  final sent = <String>[];

  @override
  Future<WidgetConfig> loadConfig() async => WidgetConfig.fromJson({
        'widget_id': 'w1',
        'agent_name': 'Muse',
        'theme': {'layout': 'assistant'},
        'suggestion_prompts': [],
      });

  @override
  Future<WidgetChatHistory> loadHistoryBundle({
    String? userId,
    String? sessionId,
    String? conversationId,
    int limit = 50,
  }) async =>
      const WidgetChatHistory(conversationId: null, messages: []);

  @override
  Stream<SseEvent> sendMessage(
    String message, {
    String? conversationId,
    String? sessionId,
    WidgetUser? user,
    String? userHash,
    bool forceNew = false,
    String? userEmail,
    String? userPhone,
    List<SitePage> pages = const [],
  }) {
    sent.add(message);
    return Stream.fromIterable(replies.removeAt(0));
  }
}

ToolStatusEvent _tool(String status, {String description = ''}) =>
    ToolStatusEvent(
        toolName: 'block_riders', status: status, description: description);

void main() {
  late _ScriptedClient client;
  late SynkoraChatController controller;

  Future<void> start(List<List<SseEvent>> replies) async {
    client = _ScriptedClient(replies);
    controller = SynkoraChatController(
        client: client, cacheDatabase: CacheDatabase(NativeDatabase.memory()));
    await controller.init();
  }

  final plan = ChangePlan(
    title: 'Block 20 riders',
    steps: const [
      PlanStep('Set 20 riders to `Blocked`, with the reason `Fraud hold`.'),
      PlanStep('Add a review flag to each rider.'),
    ],
    confirmLabel: 'Block 20 riders',
  );

  test('a change is shown on a card and waits for the user', () async {
    await start([
      [
        TextChunkEvent('This changes **20 rider accounts**.'),
        ConfirmationRequiredEvent(plan),
        DoneEvent('c1')
      ],
    ]);

    await controller.send('Block all 20 and flag for review');

    final answer = controller.messages.last;
    expect(controller.planFor(answer.id)?.title, 'Block 20 riders');
    expect(controller.planFor(answer.id)?.status, ChangePlanStatus.proposed);
  });

  test('confirming sends no chat bubble and ticks steps off as they are done',
      () async {
    await start([
      [ConfirmationRequiredEvent(plan), DoneEvent('c1')],
      [
        _tool('started',
            description:
                'Set 20 riders to Blocked, with the reason Fraud hold'),
        _tool('completed'),
        TextChunkEvent('Done.'),
        DoneEvent('c1'),
      ],
    ]);
    await controller.send('Block all 20 and flag for review');
    final cardId = controller.messages.last.id;
    final userBubbles =
        controller.messages.where((m) => m.role == MessageRole.user).length;

    await controller.confirmPlan(cardId);

    expect(client.sent.last, 'Confirmed: Block 20 riders');
    expect(controller.messages.where((m) => m.role == MessageRole.user).length,
        userBubbles);
    final card = controller.planFor(cardId)!;
    expect(card.status, ChangePlanStatus.confirmed);
    expect(card.steps.map((s) => s.state),
        [PlanStepState.done, PlanStepState.pending]);
    expect(card.progress, 0.5);
  });

  test('a step is found by its number, or by its words when reworded',
      () async {
    await start([
      [ConfirmationRequiredEvent(plan), DoneEvent('c1')],
      [
        ToolStatusEvent(
            toolName: 'flag',
            status: 'started',
            description: '2. Flagging them for review'),
        ToolStatusEvent(toolName: 'flag', status: 'completed', description: ''),
        ToolStatusEvent(
            toolName: 'block',
            status: 'started',
            description: 'Setting the 20 riders to Blocked for fraud'),
        ToolStatusEvent(
            toolName: 'block', status: 'completed', description: ''),
        DoneEvent('c1'),
      ],
    ]);
    await controller.send('Block all 20 and flag for review');
    final cardId = controller.messages.last.id;

    await controller.confirmPlan(cardId);

    expect(controller.planFor(cardId)!.steps.map((s) => s.state),
        [PlanStepState.done, PlanStepState.done]);
    expect(controller.planFor(cardId)!.progress, 1);
  });

  test('a failed step shows as failed', () async {
    await start([
      [ConfirmationRequiredEvent(plan), DoneEvent('c1')],
      [
        _tool('started', description: 'Add a review flag to each rider'),
        _tool('error'),
        DoneEvent('c1')
      ],
    ]);
    await controller.send('Block all 20 and flag for review');
    final cardId = controller.messages.last.id;

    await controller.confirmPlan(cardId);

    expect(controller.planFor(cardId)!.steps.map((s) => s.state),
        [PlanStepState.pending, PlanStepState.failed]);
  });

  test('cancelling makes no change', () async {
    await start([
      [ConfirmationRequiredEvent(plan), DoneEvent('c1')],
      [TextChunkEvent('Okay, nothing changed.'), DoneEvent('c1')],
    ]);
    await controller.send('Block all 20 and flag for review');
    final cardId = controller.messages.last.id;

    await controller.cancelPlan(cardId);

    expect(client.sent.last, 'Cancelled: Block 20 riders');
    expect(controller.planFor(cardId)!.status, ChangePlanStatus.cancelled);
  });

  test('other tool calls show as live steps in the agent\'s words', () async {
    final seen = <List<String>>[];
    await start([
      [
        ToolStatusEvent(
            toolName: 'riders',
            status: 'started',
            description: 'Finding riders with failed payments'),
        ToolStatusEvent(
            toolName: 'riders', status: 'completed', description: ''),
        DoneEvent('c1'),
      ],
    ]);
    controller.addListener(
        () => seen.add([for (final step in controller.activity) step.label]));

    await controller.send('Who failed to pay?');

    expect(
        seen.any(
            (labels) => labels.contains('Finding riders with failed payments')),
        isTrue);
  });

  test('the steps stay with the finished answer, each reply its own', () async {
    await start([
      [
        ToolStatusEvent(
            toolName: 'riders',
            status: 'started',
            description: 'Finding riders with failed payments'),
        ToolStatusEvent(
            toolName: 'riders', status: 'completed', description: ''),
        ToolStatusEvent(
            toolName: 'trips',
            status: 'started',
            description: 'Checking their last trips'),
        TextChunkEvent('Found 3 riders.'),
        DoneEvent('c1'),
      ],
      [TextChunkEvent('Nothing yesterday.'), DoneEvent('c1')],
    ]);

    await controller.send('Who failed to pay?');
    final first = controller.messages.lastWhere((m) => m.content.isNotEmpty);
    final steps = controller.stepsFor(first.id);
    expect([for (final step in steps) step.label],
        ['Finding riders with failed payments', 'Checking their last trips']);
    expect(steps.every((step) => step.done), isTrue);

    await controller.send('And yesterday?');
    final second = controller.messages.last;
    expect(controller.stepsFor(second.id), isEmpty);
    expect(controller.stepsFor(first.id), hasLength(2));
  });
}
