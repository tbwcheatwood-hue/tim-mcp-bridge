// ignore_for_file: deprecated_member_use
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  testWidgets('renders fixture text', (tester) async {
    await tester.pumpWidget(
      const MaterialApp(
        home: Scaffold(body: Text('flutter fixture ok')),
      ),
    );
    expect(find.text('flutter fixture ok'), findsOneWidget);
  });
}
