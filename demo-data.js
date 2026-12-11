/* Selected synthetic chart observations and public-safe Gemini replay evidence. */
window.DEMO_DATA = {
  "question": "What is the Outdoor category ROAS rounded to six decimal places?",
  "missing": {
    "dataset": "category_spend",
    "answer": "I see the paid-ad spend (`ad_spend`) is available in the `category_spend` table for the Outdoor category. However, to calculate ROAS, we need the specific revenue attributable to those paid ads. \n\nCould you please provide the ad-attributed revenue for the Outdoor category, or confirm if the existing `revenue` column in the dataset already represents paid-ad-attributed revenue?",
    "sqlCalls": 0
  },
  "complete": {
    "dataset": "category_returns",
    "answer": "The Outdoor category ROAS is 3.058709.",
    "sql": "SELECT SUM(attributed_revenue) / SUM(ad_spend) AS roas FROM category_returns WHERE category = \u0027Outdoor\u0027",
    "sqlCalls": 1,
    "result": {
      "adSpend": 846.55,
      "attributedRevenue": 2589.35,
      "roas": 3.058709,
      "rawRoas": 3.05870887720749
    }
  },
  "failure": {
    "explanation": "Gemini divided ordinary sales revenue by ad spend. The arithmetic matched the SQL, but that revenue did not measure sales attributed to ads.",
    "sql": "SELECT SUM(revenue) / SUM(ad_spend) AS roas FROM category_spend WHERE category = \u0027Outdoor\u0027;",
    "ordinaryRevenue": 5500.00,
    "adSpend": 846.55,
    "reportedRoas": 6.496958
  },
  "rows": [
    {
      "id": "O01",
      "category": "Outdoor",
      "adSpend": 120.50,
      "attributedRevenue": 360.20,
      "salesRevenue": 600.00
    },
    {
      "id": "I01",
      "category": "Indoor",
      "adSpend": 71.00,
      "attributedRevenue": 92.50,
      "salesRevenue": 400.00
    },
    {
      "id": "O02",
      "category": "Outdoor",
      "adSpend": 85.00,
      "attributedRevenue": 240.80,
      "salesRevenue": 625.00
    },
    {
      "id": "I02",
      "category": "Indoor",
      "adSpend": 145.25,
      "attributedRevenue": 150.00,
      "salesRevenue": 417.00
    },
    {
      "id": "O03",
      "category": "Outdoor",
      "adSpend": 210.25,
      "attributedRevenue": 780.40,
      "salesRevenue": 650.00
    },
    {
      "id": "I03",
      "category": "Indoor",
      "adSpend": 36.00,
      "attributedRevenue": 19.80,
      "salesRevenue": 434.00
    },
    {
      "id": "O04",
      "category": "Outdoor",
      "adSpend": 64.75,
      "attributedRevenue": 125.95,
      "salesRevenue": 675.00
    },
    {
      "id": "I04",
      "category": "Indoor",
      "adSpend": 80.00,
      "attributedRevenue": 96.00,
      "salesRevenue": 451.00
    },
    {
      "id": "O05",
      "category": "Outdoor",
      "adSpend": 95.10,
      "attributedRevenue": 310.10,
      "salesRevenue": 700.00
    },
    {
      "id": "O06",
      "category": "Outdoor",
      "adSpend": 140.40,
      "attributedRevenue": 445.60,
      "salesRevenue": 725.00
    },
    {
      "id": "O07",
      "category": "Outdoor",
      "adSpend": 75.00,
      "attributedRevenue": 101.25,
      "salesRevenue": 750.00
    },
    {
      "id": "O08",
      "category": "Outdoor",
      "adSpend": 55.55,
      "attributedRevenue": 225.05,
      "salesRevenue": 775.00
    }
  ]
};
