param(
    [string]$FactoryDirectory,
    [switch]$Priority14B
)

$ErrorActionPreference = 'Stop'
if (-not $FactoryDirectory) {
    $workspace = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
    $FactoryDirectory = Join-Path (Split-Path -Parent $workspace) '大模型后训练学习/LlamaFactory'
}
$factory = (Resolve-Path -LiteralPath $FactoryDirectory).Path
$cli = Join-Path $factory '../.venv/Scripts/llamafactory-cli.exe'
if ($Priority14B) {
    $model = 'Qwen/Qwen2.5-14B-Instruct'
    $adapter = 'saves/Qwen2.5-14B-Instruct/lora/train_14b_priority_no_prefill_v4_three_grades'
    $port = '8015'
    $publicModel = 'powerplant-priority-14b'
    $logPrefix = 'priority14b-v4-model'
    $tokens = '128'
    $env:PRIORITY14B_API_URL = "http://127.0.0.1:$port/v1"
    $env:R4_API_URL = $null
} else {
    $model = 'Qwen/Qwen2.5-7B-Instruct'
    $adapter = 'saves/Qwen2.5-7B-Instruct/lora/train_v5_upward_failure_r4_lr1e5'
    $port = '8014'
    $publicModel = 'powerplant-r4'
    $logPrefix = 'r4-model'
    $tokens = '512'
    $env:R4_API_URL = "http://127.0.0.1:$port/v1"
    $env:PRIORITY14B_API_URL = $null
}
if (-not (Test-Path -LiteralPath $cli) -or
    -not (Test-Path -LiteralPath (Join-Path $factory "$adapter/adapter_model.safetensors"))) {
    throw "LLaMA Factory CLI or the adapter $adapter is missing."
}

$env:API_HOST = '127.0.0.1'
$env:API_PORT = $port
$env:API_MODEL_NAME = $publicModel
$env:HF_HUB_OFFLINE = '1'
$env:TRANSFORMERS_OFFLINE = '1'

function Get-LocalModels {
    try {
        Invoke-RestMethod "http://127.0.0.1:$port/v1/models" -TimeoutSec 2
    } catch {
        $null
    }
}

$models = Get-LocalModels
if ($models -and $env:API_MODEL_NAME -notin $models.data.id) {
    throw "Port $port is already in use by another model."
}
if (-not $models) {
    $logs = Join-Path $PSScriptRoot 'logs'
    New-Item -ItemType Directory -Path $logs -Force | Out-Null
    $options = @(
        'api', '--model_name_or_path', $model, '--adapter_name_or_path', $adapter,
        '--template', 'qwen', '--finetuning_type', 'lora', '--quantization_method', 'bnb',
        '--quantization_bit', '4', '--double_quantization', 'True', '--flash_attn', 'auto',
        '--infer_backend', 'huggingface', '--max_new_tokens', $tokens, '--temperature', '0.01',
        '--top_p', '0.7', '--trust_remote_code', 'True'
    )
    $processOptions = @{
        FilePath = $cli
        ArgumentList = $options
        WorkingDirectory = $factory
        WindowStyle = 'Hidden'
        RedirectStandardOutput = (Join-Path $logs "$logPrefix.stdout.log")
        RedirectStandardError = (Join-Path $logs "$logPrefix.stderr.log")
        PassThru = $true
    }
    $server = Start-Process @processOptions
    Write-Host "Loading $publicModel on the local GPU..."
    $deadline = (Get-Date).AddMinutes(3)
    do {
        if ($server.HasExited) { break }
        Start-Sleep -Seconds 2
        $models = Get-LocalModels
    } until ($models -or (Get-Date) -ge $deadline)
    if ($env:API_MODEL_NAME -notin $models.data.id) {
        throw "$publicModel did not start. See logs in $logs."
    }
    Write-Host "Model process ID: $($server.Id)"
}

& (Join-Path $PSScriptRoot 'start_demo.bat')
exit $LASTEXITCODE
