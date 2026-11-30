# Ukraine Electricity Extra Outages
Parser of schedules for electricity outages within Ukraine.<br>
Created as addition to [https://github.com/fastiuk/ukraine-energy-monitor/tree/main](https://github.com/Svitlobot-official) and cover regions which are missed within https://github.com/fastiuk/ukraine-energy-monitor/tree/main.
## Files
[data/index.json](https://github.com/ovasylenko-ctrl/ukraine-outages-extra/blob/main/data/index.json) - list of all endpoints with power outages data<br>
/data/region/X.X.json - endpoint for the respective 'X.X' group of power outages schedule within respective 'region'.
## Sources
[Kirovohrad region](https://t.me/s/SvitloKropyvnytskyiMisto) <br>
[Mykolaiv](https://off.energy.mk.ua/api/v2/schedule/active)<br>
[Sumy](https://www.soe.com.ua/press-service/news)<br>
[Volynska](https://api-voe-poweron.inneti.net/api/options?option_key%5B%5D=pw_gpv_image_today&option_key%5B%5D=pw_gpv_image_tomorrow)
## License
MIT License
