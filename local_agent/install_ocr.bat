@echo off
rem Windows version of install_ocr.sh. Installs the free, offline number-plate
rem recognition stack for the camera agent:
rem   - open-image-models plate finder (MIT), about 8 MB, downloaded on first run
rem   - Awiros ANPR-OCR Indian-plate reader (Apache-2.0), about 150 MB
rem   - fast-plate-ocr cross-check reader (MIT), about 5 MB, downloaded on first run
rem   - PaddlePaddle runtime + the PaddleOCR model code (Apache-2.0)
rem Uses curl.exe and tar.exe, which come with Windows 10 (1803 or later) and 11.
rem Run install_agent.bat first (it calls this file). Re-running is safe;
rem finished steps are skipped.
setlocal
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
set "MODELS=%~dp0models"
rem Version tested with this agent - keep in step with install_ocr.sh.
set "PADDLEOCR_COMMIT=dab3fe35379033fdcb2d0e9572fac0b36c9a9ebf"

if not exist "%PY%" (
  echo Virtual env not found. Run install_agent.bat first.
  exit /b 1
)

echo.
echo ==^> Installing plate-recognition packages - PaddlePaddle is a large download
"%PY%" -m pip install -r requirements-base.txt || goto :err
"%PY%" -m pip install -r requirements-detection.txt || goto :err
if not exist "%MODELS%\awiros" mkdir "%MODELS%\awiros"

if exist "%MODELS%\PaddleOCR\ppocr\__init__.py" goto :paddle_ok
echo.
echo ==^> Fetching PaddleOCR model code
if exist "%MODELS%\PaddleOCR" rmdir /s /q "%MODELS%\PaddleOCR"
if exist "%MODELS%\PaddleOCR-%PADDLEOCR_COMMIT%" rmdir /s /q "%MODELS%\PaddleOCR-%PADDLEOCR_COMMIT%"
curl.exe -fL --retry 3 -o "%MODELS%\paddleocr.zip" "https://github.com/PaddlePaddle/PaddleOCR/archive/%PADDLEOCR_COMMIT%.zip" || goto :err
rem Only the model code (ppocr) and tools are needed. Skipping the rest of the
rem repository keeps the download on disk small and the paths short.
tar.exe -xf "%MODELS%\paddleocr.zip" -C "%MODELS%" "PaddleOCR-%PADDLEOCR_COMMIT%/ppocr" "PaddleOCR-%PADDLEOCR_COMMIT%/tools" || goto :err
ren "%MODELS%\PaddleOCR-%PADDLEOCR_COMMIT%" PaddleOCR || goto :err
del "%MODELS%\paddleocr.zip"
:paddle_ok

if exist "%MODELS%\awiros\model.safetensors" if exist "%MODELS%\awiros\en_dict.txt" goto :awiros_ok
echo.
echo ==^> Downloading Awiros ANPR-OCR model - about 150 MB
for %%r in (Awiros/anpr-ocr surendran0m07/anpr-ocr) do (
  if not exist "%MODELS%\awiros\model.safetensors" call :fetch_awiros %%r
)
if not exist "%MODELS%\awiros\model.safetensors" echo    WARNING: Could not download Awiros - the agent will use fast-plate-ocr instead.
:awiros_ok

echo.
echo ==^> Loading every model once - downloads the small ONNX models
"%PY%" -c "import logging; logging.basicConfig(level=logging.INFO, format='   %%(message)s'); from plate_ocr import PlateFinder, PlateReader; PlateFinder(); r = PlateReader(); print(); print('   Plate reader:', r.description)" || goto :err

echo.
echo === Plate recognition installed ===
echo Make sure .env has ENABLE_LOCAL_DETECTION=true, then run:  start_agent.bat --test
exit /b 0

:err
echo.
echo Plate-recognition setup failed - see the messages above. Re-running is safe.
exit /b 1

rem Downloads the three Awiros files from one Hugging Face repo. Files are
rem moved into place only when all three arrived, so a failed try leaves nothing half-done.
:fetch_awiros
set "BASE=https://huggingface.co/%~1/resolve/main"
curl.exe -fL --retry 3 -o "%MODELS%\awiros\en_dict.txt.part" "%BASE%/en_dict.txt" || exit /b 1
curl.exe -fL --retry 3 -o "%MODELS%\awiros\LICENSE.part" "%BASE%/LICENSE" || exit /b 1
curl.exe -fL --retry 3 -o "%MODELS%\awiros\model.safetensors.part" "%BASE%/model.safetensors" || exit /b 1
move /Y "%MODELS%\awiros\en_dict.txt.part" "%MODELS%\awiros\en_dict.txt" >nul
move /Y "%MODELS%\awiros\LICENSE.part" "%MODELS%\awiros\LICENSE" >nul
move /Y "%MODELS%\awiros\model.safetensors.part" "%MODELS%\awiros\model.safetensors" >nul
echo    from huggingface.co/%~1
exit /b 0
