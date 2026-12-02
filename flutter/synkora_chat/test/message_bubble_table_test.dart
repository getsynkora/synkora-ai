import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synkora_chat/src/client/models.dart';
import 'package:synkora_chat/src/ui/markdown_segments.dart';
import 'package:synkora_chat/src/ui/message_bubble.dart';

const _pricingReply =
    '''Let me check the pricing for your fleet right away. The minimum ride fees vary by vehicle type:

| Vehicle Type | Minimum Fee | Per Minute | Unlock Fee |
|---|---|---|---|
| Cargo Bike | 50.00 BDT | 3.00 BDT | 10.00 BDT |
| E-Bike | 40.00 BDT | 2.50 BDT | 10.00 BDT |
| Scooter | 30.00 BDT | 2.00 BDT | 10.00 BDT |
| Scooter Pro | 45.00 BDT | 2.75 BDT | 10.00 BDT |
| Bike | 20.00 BDT | 1.00 BDT | 5.00 BDT |

This is the minimum you'll be charged per ride, even for very short trips. Let me know if you have any other questions!''';

void main() {
  group('splitMarkdownTables', () {
    test('text with no table is one text segment', () {
      expect(splitMarkdownTables('Hello\n\nworld'),
          [const MarkdownSegment('Hello\n\nworld', isTable: false)]);
    });

    test('separates a table from the text around it', () {
      final segments = splitMarkdownTables(_pricingReply);
      expect(segments.map((s) => s.isTable), [false, true, false]);
      expect(segments[1].text.split('\n'), hasLength(7));
      expect(segments[1].text, startsWith('| Vehicle Type |'));
      expect(segments[2].text, contains('This is the minimum'));
    });

    test('a table without outer pipes, straight after a line of text', () {
      final segments = splitMarkdownTables(
          'Fees:\nType | Fee\n:--- | ---:\nBike | 20\nDone.');
      expect(segments.map((s) => s.isTable), [false, true, false]);
      expect(segments[1].text, 'Type | Fee\n:--- | ---:\nBike | 20');
      expect(segments[2].text, 'Done.');
    });

    test('two tables stay separate', () {
      final segments = splitMarkdownTables(
          '| a |\n|---|\n| 1 |\n\nand\n\n| b |\n|---|\n| 2 |');
      expect(segments.map((s) => s.isTable), [true, false, true]);
    });

    test('pipes inside a code fence are not a table', () {
      const md = '```\n| a | b |\n|---|---|\n```';
      expect(
          splitMarkdownTables(md), [const MarkdownSegment(md, isTable: false)]);
    });

    test('a pipe in plain text is not a table', () {
      const md = 'Use A | B to choose.\nNext line.';
      expect(
          splitMarkdownTables(md), [const MarkdownSegment(md, isTable: false)]);
    });

    test('a half-streamed table (no separator yet) stays text', () {
      expect(splitMarkdownTables('Fees:\n\n| Vehicle | Fee |').single.isTable,
          isFalse);
    });
  });

  group('agent bubble on a phone', () {
    Future<void> pumpBubble(WidgetTester tester, String content) async {
      tester.view.physicalSize = const Size(360, 800);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.reset);
      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body: ListView(children: [
            MessageBubble(
              message: ChatMessage(
                id: '1',
                role: MessageRole.assistant,
                content: content,
                timestamp: DateTime.now(),
              ),
              primaryColor: Colors.teal,
              agentName: 'Otomate',
            ),
          ]),
        ),
      ));
      await tester.pumpAndSettle();
    }

    testWidgets(
        'a wide table scrolls on its own; the text wraps inside the screen',
        (tester) async {
      await pumpBubble(tester, _pricingReply);
      expect(tester.takeException(), isNull);

      // Exactly one sideways scroller, and it holds the table, not the text.
      final scrollers = find.byWidgetPredicate(
        (w) =>
            w is SingleChildScrollView && w.scrollDirection == Axis.horizontal,
      );
      expect(scrollers, findsOneWidget);
      expect(find.descendant(of: scrollers, matching: find.text('Scooter Pro')),
          findsOneWidget);
      expect(
          find.descendant(
              of: scrollers,
              matching: find.textContaining('This is the minimum')),
          findsNothing);

      // The paragraphs are laid out within the screen, so nothing is cut off.
      for (final text in ['Let me check the pricing', 'This is the minimum']) {
        final box = tester.getRect(find.textContaining(text));
        expect(box.right, lessThanOrEqualTo(360),
            reason: '"$text" runs past the screen edge');
      }

      // All four columns are there, reachable by scrolling the table.
      expect(find.text('Unlock Fee'), findsOneWidget);
      final scrollable = tester.state<ScrollableState>(
        find.descendant(of: scrollers, matching: find.byType(Scrollable)),
      );
      expect(scrollable.position.maxScrollExtent, greaterThan(0));
    });

    testWidgets('a reply without a table has no sideways scroller',
        (tester) async {
      await pumpBubble(
          tester, 'Your wallet balance is **120.00 BDT**. Anything else?');
      expect(tester.takeException(), isNull);
      expect(
        find.byWidgetPredicate((w) =>
            w is SingleChildScrollView && w.scrollDirection == Axis.horizontal),
        findsNothing,
      );
    });

    testWidgets('a narrow table fits without scrolling', (tester) async {
      await pumpBubble(
          tester, 'Your pass:\n\n| Pass | Days |\n|---|---|\n| Weekly | 3 |');
      expect(tester.takeException(), isNull);
      final scrollable = tester.state<ScrollableState>(find.descendant(
        of: find.byWidgetPredicate((w) =>
            w is SingleChildScrollView && w.scrollDirection == Axis.horizontal),
        matching: find.byType(Scrollable),
      ));
      expect(scrollable.position.maxScrollExtent, 0);
    });
  });
}
