import unittest
from dataclasses import replace
from menu_matcher.engine import Item, match_menus, fit_price, conflicts, name_norm, price_reference, similarity
from menu_matcher.jev import Jev


def item(i,name,price=1000,source='pos',category='Entrees',**kw):
    return Item(str(i),'restaurant',source,name,category,price_cents=price,fulfillment='pickup',**kw)


def menus(ratios):
    names=['Chicken Shawarma','Beef Kabob','Lamb Chops','Shrimp Rice','Falafel Bowl','Hummus Plate','Fish Sandwich','Vegetable Soup']
    a=[item(i,n,1000+i*100) for i,n in enumerate(names[:len(ratios)])]
    b=[replace(x,source='dd',price_cents=round(x.price_cents*r)) for x,r in zip(a,ratios)]
    return a,b


class MatcherTests(unittest.TestCase):
    def test_text_similarity_is_symmetric(self):
        for a,b in [('tide','diet'),('Sauces','Extras'),('Featured Items','Specials'),
                    ('Young Chow Fried Rice','House special fried rice'),
                    ('3 patties & white rice','Onion, Bean spourt, Chicken and egg with gravy on the side')]:
            self.assertEqual(similarity(a,b),similarity(b,a))
        self.assertEqual(similarity('tide','diet'),.375)
    def test_matcher_supplies_independent_reference_to_contextual_judge(self):
        a,b=menus([1.2]*8);b[0].name='Chickn Shawarma'
        class Judge:
            def judge_with_price_reference(self,left,rights,reference):
                self.reference=reference
                return {x.id:dict(same_item=.99,same_variant=.99) for x in rights}
        judge=Judge();r=match_menus(a,b,judge,max_judgments=1)
        self.assertEqual(r['judgment_requests'],1)
        stats=judge.reference['comparisons'][0]['restaurant']
        self.assertAlmostEqual(stats['mean_price_ratio'],1.2)
        self.assertNotIn(['0','0'],stats['anchor_pairs'])
        self.assertTrue(any('jev_price_reference' in p for p in r['candidates']))
    def test_price_reference_excludes_shortlist_and_reports_mean(self):
        a,b=menus([1.2]*8)
        ref=price_reference(a[0],[b[0],b[1]],list(zip(a,b)))
        stats=ref['comparisons'][0]['restaurant']
        self.assertEqual(stats['anchor_count'],6)
        self.assertAlmostEqual(stats['mean_markup_percent'],20)
        self.assertTrue(stats['consistent_ratio'])
        self.assertTrue(stats['fulfillment_verified'])
        self.assertFalse(any(x in ['0','1'] for pair in stats['anchor_pairs'] for x in pair))
    def test_price_reference_unknown_modes_and_irregularity_disclosed(self):
        a,b=menus([.8,1,1.2,1.4,1.6,1.8,2,2.2])
        for x in a:x.fulfillment='unknown'
        stats=price_reference(a[0],[b[0]],list(zip(a,b)))['comparisons'][0]['restaurant']
        self.assertFalse(stats['consistent_ratio'])
        self.assertFalse(stats['fulfillment_verified'])
        self.assertGreater(stats['markup_stddev_percentage_points'],0)
    def test_price_reference_scope_and_promotions(self):
        a,b=menus([1.2]*8)
        for x in b:x.restaurant_id='other'
        stats=price_reference(a[0],[b[0]],list(zip(a,b)))['comparisons'][0]['restaurant']
        self.assertEqual(stats['status'],'unavailable')
        for x in b:x.restaurant_id='restaurant';x.promotion=True
        self.assertEqual(price_reference(a[0],[b[0]],list(zip(a,b)))['comparisons'][0]['restaurant']['anchor_count'],0)
    def test_most_ordered_is_popularity_only(self):
        a=[item(1,'Fries')]
        b=[item(2,'Fries',source='dd'),item(3,'Fries',source='dd',category='Most Ordered')]
        r=match_menus(a,b)
        self.assertEqual(len(r['matches']),1)
        self.assertEqual(r['matches'][0]['right_id'],'2')
        self.assertEqual(r['popularity_observations'][0]['linked_item_ids'],['2'])
        self.assertFalse(any(x['right_id']=='3' for x in r['candidates']))
    def test_only_popularity_shelf_never_matches(self):
        r=match_menus([item(1,'Fries')],[item(2,'Fries',source='dd',category='Most Ordered')])
        self.assertFalse(r['matches'])
        self.assertEqual(r['popularity_observations'][0]['linked_item_ids'],[])
    def test_bilingual_names_match_without_jev(self):
        a=item(1,'48. Roast Pork with Bean Sprouts')
        b=item(2,'48. Roast Pork with Bean Sprouts 芽菜叉烧',source='dd')
        self.assertEqual(len(match_menus([a],[b])['matches']),1)
        self.assertEqual(b.name,'48. Roast Pork with Bean Sprouts 芽菜叉烧')
        self.assertEqual(name_norm('Crème brûlée 焦糖布丁'),'creme brulee')
    def test_non_latin_only_names_preserved(self):
        for name in ['叉烧','48. 叉烧','L12 叉烧']:
            self.assertIn('叉烧',name_norm(name))
        self.assertFalse(match_menus([item(1,'叉烧')],[item(2,'蘑菇鸡',source='dd')])['matches'])
    def test_bilingual_normalization_collision_remains_ambiguous(self):
        a=[item(1,'Dumplings 猪肉'),item(2,'Dumplings 鸡肉')]
        b=[item(3,'Dumplings',source='dd')]
        self.assertFalse(match_menus(a,b)['matches'])
    def test_uniform_markup(self):
        a,b=menus([1.2]*8);r=match_menus(a,b)
        self.assertEqual(len(r['matches']),8)
        self.assertAlmostEqual(r['price_models']['global_model']['factor'],1.2)
        self.assertEqual(r['matches'][0]['price']['anchors'],7) # leave-one-out
    def test_category_markup(self):
        a,b=menus([1]*4+[1.3]*4)
        for i in range(4):a[i].category=b[i].category='Drinks'
        r=match_menus(a,b)
        self.assertIsNone(r['price_models']['global_model'])
        self.assertEqual([x['model']['factor'] for x in r['price_models']['categories']],[1,1.3])

    def test_same_category_names_train_markup_despite_duplicates_in_another_category(self):
        names = ['Alfredo', 'Hawaiian', 'Margherita', 'Pepperoni', 'Veggie', 'Meat Lover']
        left = [item(i, name, 1000 + i * 100, category='Medium Pizza') for i, name in enumerate(names)]
        right = [
            item(i, entry.name, entry.price_cents * 117 // 100, source='dd', category='medium pizza')
            for i, entry in enumerate(left)
        ]
        duplicates = [
            replace(entry, id='other-' + entry.id, category='Pizza', price_cents=entry.price_cents + 200)
            for entry in right
        ]

        class Judge:
            def judge_with_price_reference(self, left, rights, reference):
                self.left_id = left.id
                self.references = dict(zip((right.id for right in rights), reference['comparisons']))
                return {}

        judge = Judge()
        report = match_menus(left, right + duplicates, judge, max_judgments=1)
        self.assertEqual(report['anchors'], [])
        self.assertEqual(report['matches'], [])
        self.assertEqual(report['price_anchors'], [[entry.id, entry.id] for entry in left])
        self.assertAlmostEqual(report['price_models']['global_model']['factor'], 1.17)
        candidate = next(pair for pair in report['candidates'] if pair['left_id'] == pair['right_id'] == '0')
        self.assertEqual(candidate['status'], 'review')
        self.assertEqual(candidate['price']['level'], 'category')
        self.assertEqual(candidate['price']['expected_cents'], 1170)
        self.assertEqual(candidate['price']['anchor_pairs'], [[entry.id, entry.id] for entry in left[1:]])
        category_reference = judge.references[judge.left_id]['category_pair']
        self.assertEqual(category_reference['anchor_count'], 5)
        self.assertAlmostEqual(category_reference['mean_price_ratio'], 1.17)

    def test_same_category_price_anchors_exclude_in_section_ambiguity_and_variant_conflicts(self):
        a = item(1, 'Alfredo', category='Pizza', attributes={'inches': '12'})
        b = replace(a, source='dd')
        for right in ([b, replace(b, id='2')], [replace(b, attributes={'inches': '16'})]):
            with self.subTest(right=right):
                self.assertEqual(match_menus([a], right)['price_anchors'], [])

    def test_irregular_price_disabled(self):
        a,b=menus([.8,1,1.2,1.4,1.6,1.8,2,2.2]);r=match_menus(a,b)
        self.assertIsNone(r['price_models']['global_model'])
        self.assertTrue(all(p['price'] is None for p in r['matches']))
    def test_outlier_downgraded_not_used_to_prove_itself(self):
        a,b=menus([1.2]*7+[2]);r=match_menus(a,b)
        self.assertFalse(any(p['left_id']=='7' for p in r['matches']))
        self.assertTrue(next(p for p in r['candidates'] if p['left_id']==p['right_id']=='7')['price_conflict'])
    def test_tiers_sizes_counts_protein(self):
        for a,b in [('L25. General Tsos Chicken (Lunch)','C14. General Tsos Chicken (Combo Plate)'),('Small Pizza','Large Pizza'),('6 pc Wings','12 pc Wings'),('Chicken Shawarma','Beef Shawarma')]:
            self.assertTrue(conflicts(item(1,a),item(2,b,source='dd')))
            self.assertFalse(match_menus([item(1,a)],[item(2,b,source='dd')])['matches'])
    def test_unknown_tier_review(self):
        r=match_menus([item(1,'General Tsos Chicken',category='Lunch')],[item(2,'General Tsos Chicken',source='dd')])
        self.assertFalse(r['matches'])
    def test_duplicate_names_not_collapsed(self):
        r=match_menus([item(1,'Fries'),item(2,'Fries')],[item(3,'Fries',source='dd')])
        self.assertFalse(r['matches']);self.assertEqual(len(r['unmatched_left']),2)
    def test_price_cannot_match_unrelated_dish(self):
        self.assertFalse(match_menus([item(1,'Chicken Shawarma')],[item(2,'Chocolate Cake',1200,source='dd')])['matches'])
    def test_promotion_unknown_currency_basis(self):
        a,b=menus([1.2]*8)
        for attr,value in [('promotion',True),('fulfillment','unknown'),('currency','CAD'),('price_basis','required_minimum')]:
            bb=[replace(x,**{attr:value}) for x in b]
            self.assertIsNone(fit_price(list(zip(a,bb)),4))
    def test_jev_and_cache_shape(self):
        a=[item(1,'Chickn Shwarma')];b=[item(2,'Chicken Shawarma',source='dd')]
        def judge(a,bs):return {b.id:dict(same_item=.99,same_variant=.99) for b in bs}
        self.assertEqual(len(match_menus(a,b,judge)['matches']),1)
    def test_jev_cannot_override_conflict(self):
        def fail(*args):raise AssertionError('should not call')
        self.assertFalse(match_menus([item(1,'Small Pizza')],[item(2,'Large Pizza',source='dd')],fail)['matches'])
    def test_fail_closed_budget(self):
        def fail(*args):raise RuntimeError('unavailable')
        a,b=menus([1.2]*8)
        for x in b:x.name+=' Special'
        r=match_menus(a,b,fail,max_judgments=2)
        self.assertEqual(r['judgment_requests'],2);self.assertFalse(r['matches'])
    def test_jev_ambiguous_does_not_force(self):
        def judge(a,bs):return {b.id:dict(same_item=.99,same_variant=.99) for b in bs}
        r=match_menus([item(1,'Chickn Shwarma')],[item(2,'Chicken Shawarma',source='dd'),item(3,'Chicken Shawarma',source='dd')],judge)
        self.assertFalse(r['matches'])
    def test_restaurant_scope(self):
        with self.assertRaises(ValueError):match_menus([item(1,'Pizza')],[replace(item(2,'Pizza',source='dd'),restaurant_id='other')])
    def test_invalid_response(self):
        j=object.__new__(Jev)
        with self.assertRaises(ValueError):j._extract({'answers':{'same_item_0':{'type':'noul','noul':float('nan')}}},[item(1,'Pizza')])

if __name__=='__main__':unittest.main()
