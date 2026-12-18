# PolarDraw

A desktop G-code sender for Makelangelo polargraph plotters (Huge and 5). Open an SVG, place it on the board, press **Plot**: the drawing is streamed over USB with progress, Pause, Resume and Stop.

## Run

Python 3.11 or later:

```sh
python -m pip install -r requirements.txt
python app.py              # desktop window
python app.py --browser    # or in your browser, at http://127.0.0.1:8765
```

## Use

1. Plug the plotter in over USB, pick its port, keep 250000 baud, press **Connect**.
2. Set the pen's up and down angles with **Pen up** / **Pen down**.
3. Open an SVG, scale and place it. The hatched band under the motors is kept clear: the pen cannot hold a line there.
4. **Home**, **Trace page** to line up the paper, then **Plot**.

With several layers, **Pause for a pen change between layers** stops before each one; press **Continue** to go on.

G-code files, such as those saved by the Makelangelo software, can be opened and sent unchanged. Every line sent and received is logged to `serial.log` next to the settings.

## Development

```sh
python -m unittest tests.test_core tests.test_marlin tests.test_session
```

The tests run against a simulated Marlin board, no plotter needed.

## Credits

Inspired by the [Makelangelo software](https://github.com/MarginallyClever/Makelangelo-software) by Marginally Clever Robots, whose machine profiles and Marlin protocol this follows. PolarDraw is an independent project, not made or endorsed by Marginally Clever Robots.

Sibling of [BambuDraw](https://github.com/Samy-O/BambuDraw). MIT License.
