# voyage-tracker
Voyage Tracker is slack bot which tracks all the new items and all the item changes in the <a href="https://voyage.hackclub.com" target="_blank">Voyage shop </a>, It also tracks the price of each item.

## Framework Used
1) SLACK API
2) PYTHON 
3) VOYAGE API
4) SLACK Bot
5) Nest hosting

Also it uses channel ping that is directly integrated into the voyage tracker, it uses channel ping only for new items, sales, and shop deletions so that there are less frustrations among people lol xD

## Price history

The tracker records each observed regional coin-price change in
`state/price_history.json` (or `STATE_DIR` if configured). Price updates in Slack
show the percentage change and the latest five observations for the configured
region. Timestamps indicate when the tracker observed a price.

To see all recorded prices for an item locally, run
`python voyage_tracker.py --history ITEM_ID`. History starts when the tracker
first records the item, using the previous snapshot when available.
Dry runs do not save history.
