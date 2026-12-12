{
    'name': 'Construction BOQ Changes',
    'summary': 'Construction measurements, client-approved variations and revised BOQs',
    'version': '20.0.5.0.0',
    'author': 'Golok Technology',
    'category': 'Services/Project',
    'license': 'OPL-1',
    'price': 199.0,
    'currency': 'USD',
    'support': 'patelyash.gokul@gmail.com',
    'demo_url': 'mailto:patelyash.gokul@gmail.com?subject=Construction%20BOQ%20Changes%20-%20Schedule%20Demo',
    'depends': ['project', 'sale', 'uom', 'mail', 'portal', 'account'],
    'data': ['security/groups.xml', 'security/ir.access.csv',
             'security/rules.xml', 'security/measurement_rules.xml',
             'security/commercial.xml', 'views/boq_views.xml', 'views/measurement_views.xml',
             'views/portal.xml', 'views/commercial.xml',
             'security/finance.xml', 'views/finance.xml', 'views/control.xml', 'views/reports.xml'],
    'assets': {'web.assets_backend': ['gt_construction_boq_changes/static/src/*']},
    'application': True,
    'installable': True,
}


