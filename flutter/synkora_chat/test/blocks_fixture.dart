// One of every rich block, as the server sends them: the designer's refund
// conversation.

const route = [
  [52.5200, 13.4050],
  [52.5210, 13.4090],
  [52.5235, 13.4110],
];

Map<String, dynamic> routeMap() => {
      'route': route,
      'markers': [
        {
          'lat': 52.5200,
          'lng': 13.4050,
          'label': 'Start · 8:45pm',
          'kind': 'start'
        },
        {
          'lat': 52.5235,
          'lng': 13.4110,
          'label': 'Locked · 8:55pm',
          'kind': 'end'
        },
      ],
    };

final everyBlock = <Map<String, dynamic>>[
  {
    'type': 'card',
    'title': 'Trip #455654',
    'subtitle': 'Apr 20, 2025 · 8:45pm',
    'value': r'$15',
    'image_url': 'https://cdn.example.test/scooter.png',
    'highlight': true,
    'placement': 'before',
  },
  {
    'type': 'carousel',
    'title': 'Your recent trips',
    'items': [
      {
        'title': 'Trip #455654',
        'subtitle': 'Yesterday, Apr 20 · 8:45pm',
        'value': r'$15.00',
        'badge': '15 min',
        'map': routeMap(),
        'action': {'label': 'Select this trip', 'reply': 'Trip #455654'},
      },
      {
        'title': 'Trip #455612',
        'value': r'$7.00',
        'image_url': 'https://cdn.example.test/map.png',
        'action': {'label': 'Select this trip'},
      },
    ],
  },
  {'type': 'map', ...routeMap()},
  {
    'type': 'details',
    'title': 'What the trip log shows',
    'map': routeMap(),
    'rows': [
      {'icon': 'clock', 'label': 'Ride started', 'value': '8:45pm'},
      {'icon': 'lock', 'label': 'Scooter locked', 'value': '8:55pm'},
      {
        'icon': 'info',
        'label': 'Trip closed by the system',
        'value': '9:00pm',
        'tone': 'warning'
      },
    ],
    'note': '5 minutes were billed after the scooter was locked.',
    'link': {'label': 'View full receipt', 'href': '/receipts/455654'},
  },
  {
    'type': 'progress',
    'id': 'review',
    'title': 'Reviewing your refund request',
    'subtitle': 'Usually takes under a minute',
    'done_label': 'Review complete',
    'steps': [
      {'label': 'Trip log retrieved', 'state': 'done'},
      {'label': 'Lock time matched with your photo', 'state': 'done'},
      {'label': 'Recalculating the fare', 'state': 'running'},
      {'label': 'Refund decision', 'state': 'pending'},
    ],
  },
  {
    'type': 'summary',
    'rows': [
      {
        'label': 'Final fare',
        'value': r'$10.00',
        'old_value': r'$15.00',
        'note': r'Reduced by $5.00',
        'note_tone': 'positive'
      },
      {'label': 'Ride time', 'value': '10 min', 'old_value': '15 min'},
    ],
    'total': {'label': 'Refund due', 'value': r'$5.00'},
  },
  {
    'type': 'choices',
    'title': 'Do you have a photo or screenshot?',
    'subtitle': 'A parking photo helps me confirm faster.',
    'items': [
      {'label': 'Take photo', 'icon': 'camera', 'action': 'photo'},
      {'label': 'Upload parking image', 'icon': 'upload', 'action': 'upload'},
      {'label': 'Skip', 'icon': 'skip', 'reply': 'I have no photo'},
    ],
  },
];
